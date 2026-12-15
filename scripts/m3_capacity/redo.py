"""Isolated, 9B-only remeasurement of the exhausted stock and insert failures."""

import argparse
import asyncio
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from product_intel import v4_jobs as jobs
from product_intel.llm_replay import compute_chat_request_hash
from product_intel.model_client import ModelClient, long_whitespace_run
from product_intel.replay_bundle import RecordedEvent, ReplayBundle, sha256_bytes
from product_intel.replay_errors import ReplayIntegrityError
from product_intel.service import ProductIntelService
from product_intel.v4_attempts import RETRY_ROUNDS, WHITESPACE_PENALTY
from product_intel.v4_checkpoint import input_digest
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10

from . import source
from .bill import events, summarize
from .driver import MODELS, Paused, Segment, bootstrap
from .offline import replay
from .source import ids_hash, read, save, sha
from .trace import Trace, item, size

TARGETS = {"stock": 5, "insert": 1}


def readonly(path):
    if size(Path(str(path) + "-wal")):
        raise ValueError(f"Expected a closed, checkpointed trial: {path}")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    return db


def text_events(db, rid):
    rows = db.execute("""SELECT attempt_id, event_seq, event_kind, logical_call, attempt_seq, payload_json
        FROM record_events WHERE record_id=? ORDER BY attempt_id,event_seq""", (rid,))
    for row in rows:
        event = json.loads(row["payload_json"])
        if (row["event_kind"] != "llm" or row["logical_call"] != "v4.text_extract" or row["event_seq"] or row["attempt_seq"]
                or event["model"] != MODELS["9B"] or event["tier"] != "default" or event["image_refs"]
                or sha256_bytes(event["canonical_request_json"].encode()) != event["request_hash"]):
            raise ValueError(f"Expected one verified text-only 9B call per attempt: {rid}")
        yield row["attempt_id"], event


def committed_call(params, rid):
    matches = [(ref, call) for ref, call in params["attempts"].items()
               if call["recordId"] == rid and call["committed"]]
    if len(matches) != 1:
        raise ValueError(f"Expected a single committed 9B receipt: {rid}")
    return matches[0]


def original(folder, expected, permitted, frozen):
    """Check membership before fetching a snapshot, job payload or current source row."""
    done = read(folder / "done.json")
    if sha(folder / "events.jsonl") != done["events_sha256"]:
        raise ValueError(f"Original timing digest mismatch: {folder}")
    with closing(readonly(folder / "store/product_intel.db")) as store, closing(readonly(folder / "events.db")) as db:
        ids = [r[0] for r in store.execute(
            "SELECT source_record_id FROM pi_items WHERE last_attempt_status='failed' ORDER BY source_record_id")]
        if len(ids) != expected or len(set(ids)) != expected or not set(ids) <= permitted:
            raise ValueError(f"Unexpected failures or ID outside v2: {folder}")
        if frozen is None:
            reads = []
            records = source.LimitedSource(ids, lambda event, **row: reads.append(dict(event=event, **row)))
            rows = records.read_emitted_ids(ids)
            frozen = dict(reads=reads, rows={
                rid: {k: rows[rid][k] for k in ("id", "datasetName", "ruleId", "payload", "cacheRefs")}
                for rid in ids
            })
        if set(frozen["rows"]) != set(ids):
            raise ValueError("Frozen source IDs changed")
        controls = {rid: dict(allowed_v2=True, failures=[]) for rid in ids}
        for e in events(folder):
            if e["event"] in ("inbox", "read", "start"):
                for rid in controls.keys() & set(e.get("ids", [e.get("id")])):
                    controls[rid].setdefault("first_observation", dict(t=e["t"], event=e["event"]))
            if e["event"] == "commit":
                for rid, status in zip(e["ids"], e["stats"]["outcomes"], strict=True):
                    if rid in controls and status == "failed":
                        controls[rid]["failures"].append(dict(job=e["job"], commit=e["t"]))
        for rid, control in controls.items():
            row = frozen["rows"][rid]
            snap = db.execute("SELECT * FROM input_snapshots WHERE record_id=?", (rid,)).fetchone()
            snapshot = json.loads(snap["record_json"])
            if (not snap["order_preserved"] or jobs.digest(snapshot, ordered=True) != snap["record_sha256"]
                    or row["id"] != snapshot["id"] or row["datasetName"] != snapshot["datasetName"]
                    or jobs.encode(row["payload"], ordered=True) != jobs.encode(snapshot["payload"], ordered=True)):
                raise ValueError(f"Source changed: {rid}")
            old = list(text_events(db, rid))
            if len(old) != RETRY_ROUNDS + 1 or len(control["failures"]) != len(old):
                raise ValueError(f"Expected three original attempts: {rid}")
            control.update(snapshot_sha256=snap["record_sha256"], first=old[0][1])
            for (aid, event), failed in zip(old, control["failures"], strict=True):
                params = json.loads(jobs.load_job(store, failed["job"])["job_params_json"])
                ref, call = committed_call(params, rid)
                legacy = input_digest(params, {k: v for k, v in row.items() if k != "cacheRefs"})
                response = json.loads(event["response_text"])
                choice = response["choices"][0]
                run = long_whitespace_run(choice["message"]["content"])
                if (event["http_status"] != 200 or choice["finish_reason"] != "length" or not run
                        or call["role"] != "9B" or call["step"] != "text_extract" or call["status"] != "failed"
                        or call["errorType"] != "truncation" or call["inputDigest"] != legacy
                        or call["requestDigest"] != event["request_hash"]
                        or event["request_hash"] != control["first"]["request_hash"]):
                    raise ValueError(f"Original failure or digest mismatch: {rid}/{aid}")
                failed.update(attempt=aid, ref=ref, call=call, whitespace_run=run, legacy=legacy,
                              usage=response.get("usage"), with_cache_refs=input_digest(params, row),
                              response_sha256=sha256_bytes(event["response_text"].encode()))
            if len({f["legacy"] for f in control["failures"]}) != 1 or "first_observation" not in control:
                raise ValueError(f"Missing observation or changed digest: {rid}")
    return dict(records=[dict(id=rid, layer=frozen["rows"][rid]["datasetName"]) for rid in ids],
                order_sha256=ids_hash(ids), source=frozen, controls=controls, original=done)


async def seed(folder, args, stage, original_db):
    """Reproduce only the original first failure in SQLite, before the live clock starts."""
    rows = stage["source"]["rows"]
    svc = ProductIntelService(folder / "store")
    try:
        pid = bootstrap(svc, args, MODELS)
        _, _, config, settings = svc.v4.context(pid)
        # record_commits points to attempt 3. Supply the complete, validated first
        # event instead, and let the normal replay parser check its request hash.
        with closing(ReplayBundle.open_readonly(original_db, verify=False)) as bundle:
            def first(rid):
                return [RecordedEvent(0, "llm", "v4.text_extract", 0, stage["controls"][rid]["first"])]

            bundle.get_committed_record_events = first
            svc.v4.pool.model = ModelClient(settings, replay_bundle=bundle)
            ticket = jobs.freeze_manifest(svc.store, jobs.scope_for(pid, ""), list(rows.values()), config)
            with patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("live control")) as guard:
                job = await svc.v4.run(ticket, True)
                guard.assert_not_called()
            if job["failed"] != len(rows):
                raise ValueError(f"Could not reproduce first failures: {ticket}")
            for call in job["jobParams"]["attempts"].values():
                control = stage["controls"][call["recordId"]]
                if (call.get("whitespaceRun") != control["failures"][0]["whitespace_run"]
                        or call["requestDigest"] != control["first"]["request_hash"] or not call["committed"]):
                    raise ValueError("Offline control differs from original")
                control["isolated_digest"] = call["inputDigest"]
            if not all("isolated_digest" in c for c in stage["controls"].values()):
                raise ValueError("Incomplete control receipts")
    finally:
        await svc.close()
        svc.store.close()


class FrozenSource:
    def __init__(self, rows):
        self.rows = rows

    def read_emitted_ids(self, ids):
        return {rid: self.rows[rid] for rid in ids}


class PrimaryTrace(Trace):
    def client(self, settings, bundle):
        client = super().client(settings, bundle)
        endpoints = client._required_health_endpoints
        client._required_health_endpoints = lambda: [e for e in endpoints() if e[0] == "default"]
        return client

    async def sending(self, request):
        url = str(request.url)
        if request.method == "GET" and url == self.primary + "/models":
            return await super().sending(request)
        rid = item.get().get("id")
        if request.method == "POST" and url == self.primary + "/chat/completions" and rid in self.controls:
            payload = json.loads(request.content)
            penalty = payload.pop("frequency_penalty", None)
            if compute_chat_request_hash(payload)[0] == self.controls[rid]["first"]["request_hash"]:
                self("decode", frequency_penalty=penalty)
                return await super().sending(request)
        self("blocked", method=request.method)
        raise ReplayIntegrityError("Unexpected call or changed 9B input in isolated redo")


class RedoSegment(Segment):
    trace_type = PrimaryTrace

    async def workload(self):
        # The first pass is already durable. Only Segment.retry may queue new work.
        await self.resume()


def check_trial(folder, stage):
    """Join the measured wall clock to the actual committed job, never to replay time."""
    done = read(folder / "done.json")
    if done["events_sha256"] != sha(folder / "events.jsonl") or done["bundle_sha256"] != sha(folder / "events.db"):
        raise ValueError("Changed redo evidence")
    bill = summarize(folder, stage)
    runs = {rid: [] for rid in stage["controls"]}
    receipts = {}
    attempts = {}
    recorded = {}
    for e in events(folder):
        if e["event"] == "register":
            attempts["/".join(e["receipt"])] = e["id"], e["attempt"]
        if e["event"] == "recorded":
            recorded[e["id"], e["attempt"]] = e["attempt_id"]
        if e["event"] == "commit":
            for rid, status in zip(e["ids"], e["stats"]["outcomes"], strict=True):
                runs[rid].append(dict(job=e["job"], status=status, commit=e["t"]))
        if e["event"] == "archive":
            receipts[e["ref"]] = e["call"]
        if e["event"] == "finish":
            manual = e["manual"]
        if e["event"] == "blocked":
            raise ValueError("Unexpected request during isolated redo")
    path = folder / "store/product_intel.db"
    with closing(readonly(path)) as store, closing(readonly(folder / "events.db")) as db:
        pid, = store.execute("SELECT id FROM pi_profiles").fetchone()
        ledger = score_a10(export_ledger_snapshot_from_sqlite(path, profile_id=pid))
        for rid, commits in runs.items():
            control = stage["controls"][rid]
            record = store.execute("SELECT * FROM pi_items WHERE source_record_id=?", (rid,)).fetchone()
            snapshot, = db.execute("SELECT record_sha256 FROM input_snapshots WHERE record_id=?", (rid,)).fetchone()
            if (snapshot != control["snapshot_sha256"] or record["v4_seen_digest"] != control["isolated_digest"]
                    or not 1 <= len(commits) <= RETRY_ROUNDS):
                raise ValueError(f"Input or retry budget mismatch: {rid}")
            previous_run = control["failures"][0]["whitespace_run"]
            text = dict(text_events(db, rid))
            for number, commit in enumerate(commits, 1):
                params = json.loads(jobs.load_job(store, commit["job"])["job_params_json"])
                ref, call = committed_call(params, rid)
                aid = recorded[attempts[ref]]
                event = text[aid]
                canonical = json.loads(control["first"]["canonical_request_json"])
                penalty = WHITESPACE_PENALTY[number] if previous_run else None
                if penalty is not None:
                    canonical["sampling"]["frequency_penalty"] = penalty
                if (call != receipts[ref] or call["status"] != commit["status"] or not call.get("redoOf")
                        or call["requestDigest"] != event["request_hash"] or event.get("frequency_penalty") != penalty
                        or call["inputDigest"] != input_digest(params, stage["source"]["rows"][rid])
                        or call["inputDigest"] != control["isolated_digest"]
                        or call["requestDigest"] != jobs.digest(canonical) or params["retry"]["round"] != number):
                    raise ValueError(f"Wrong redo request or receipt: {rid}/{number}")
                commit.update(ref=ref, call=call, frequency_penalty=penalty, attempt=aid,
                              response_sha256=sha256_bytes(event["response_text"].encode()))
                previous_run = call.get("whitespaceRun")
            success = commits[-1]["status"] == "ok"
            if success != (record["last_attempt_status"] == "completed") or success == any(
                    r["recordId"] == rid for r in manual):
                raise ValueError(f"Ledger/manual mismatch: {rid}")
            observed = control["first_observation"]
            end = commits[-1]["commit"] if success else None
            runs[rid] = dict(allowed_v2=True, snapshot_sha256=snapshot, original=control["failures"],
                             isolated_digest=record["v4_seen_digest"], first_observation=observed,
                             retries=commits, final_commit=end,
                             original_to_success_s=end - observed["t"] if success else None,
                             redo_to_success_s=end - bill["spans"][0]["start"] if success else None)
    return dict(items=runs, a10=ledger, manual=manual, attempts=receipts,
                **{k: bill[k] for k in ("spans", "gaps", "active", "wall", "requests", "failed", "good", "debt")})


async def prepare(args, permitted, identity):
    # Publish both replayed control databases and the frozen inputs in one rename.
    # Recovery can never run a partially seeded manifest against a live endpoint.
    root = args.work_dir / "recording"
    if not root.exists():
        if args.verify or any(p.name != ".lock" and not p.name.startswith(".seed-") for p in args.work_dir.iterdir()):
            raise ValueError("Use a fresh directory or resume a frozen redo")
        with TemporaryDirectory(dir=args.work_dir, prefix=".seed-") as tmp:
            staging = Path(tmp) / "recording"
            staging.mkdir()
            args.profile_json = staging / "profile.json"
            shutil.copyfile(args.original / "profile.json", args.profile_json)
            plan = dict(identity=identity, revision=args.revision, segments={})
            for name, count in TARGETS.items():
                old = args.original / name / "0002"
                stage = original(old, count, permitted, None)
                await seed(staging / name / "0001", args, stage, old / "events.db")
                plan["segments"][name] = stage
            save(staging / "plan.json", plan)
            (staging / "plan.sha256").write_text(sha(staging / "plan.json") + "\n")
            staging.rename(root)
        return plan
    path = root / "plan.json"
    plan = read(path)
    if (sha(path) != (root / "plan.sha256").read_text().strip() or plan["identity"] != identity
            or sha(root / "profile.json") != identity["profile"] or set(plan["segments"]) != TARGETS.keys()
            or (not args.verify and plan["revision"] != args.revision)):
        raise ValueError("Isolated inputs, revision or v2 scope changed")
    for name, count in TARGETS.items():
        existing = plan["segments"][name]
        stage = original(args.original / name / "0002", count, permitted, existing["source"])
        for rid, control in stage["controls"].items():
            control["isolated_digest"] = existing["controls"][rid]["isolated_digest"]
        if stage != existing:
            raise ValueError(f"Original trial differs from frozen proof: {name}")
    return plan


async def execute(args):
    permitted = set(source.allowed(source.ALLOWED_PATH))
    root = args.work_dir / "recording"
    path = root / "plan.json"
    args.record_db = "events.db"
    identity = dict(allowed_file_sha256=source.ALLOWED_SHA, allowed_count=len(permitted),
                    profile=sha(args.original / "profile.json"), release=sha(args.m2_release), record_db=args.record_db)
    plan = await prepare(args, permitted, identity)
    args.profile_json = root / "profile.json"
    print("frozen", sha(path), identity, flush=True)
    report = {}
    for name, stage in plan["segments"].items():
        folder = root / name / "0001"
        done = folder / "done.json"
        if not done.exists() and not args.verify:
            n = stage["original"]["concurrency"]
            segment = RedoSegment(name, stage, folder, args, permitted, n,
                                  source=FrozenSource(stage["source"]["rows"]))
            segment.log.primary = args.primary_url.rstrip("/")
            segment.log.controls = stage["controls"]
            try:
                await segment.run()
            except Paused as exc:
                print(f"PAUSED {name}: {exc}. Restore 9B and repeat the command.", flush=True)
                raise SystemExit(75) from exc
            save(done, dict(revision=args.revision, concurrency=n, events_sha256=sha(folder / "events.jsonl"),
                            bundle_sha256=sha(folder / args.record_db)))
        report[name] = check_trial(folder, stage)
        print(name, "ok", report[name]["good"], "failed", len(report[name]["failed"]),
              "manual", len(report[name]["manual"]), "A10", report[name]["a10"]["status"], flush=True)
    await replay(argparse.Namespace(work_dir=root, profile_json=args.profile_json, segments=",".join(TARGETS)))
    save(args.work_dir / "redo.json", dict(plan_sha256=sha(path), revision=plan["revision"], stages=report,
                                  active_s=sum(s["active"] for s in report.values()),
                                  wall_s=sum(s["wall"] for s in report.values())))
    if any(s["failed"] or s["debt"]["n"] or s["a10"]["status"] != "pass" for s in report.values()):
        raise SystemExit(1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["record", "verify"])
    p.add_argument("--work-dir", type=Path, required=True)
    p.add_argument("--original", type=Path, default=Path("/root/attr-dev/m3-capacity-repair"))
    p.add_argument("--m2-release", type=Path,
                   default=Path("/root/attr-dev/m2_r309/rel_m2_309_cand_v1.4cd2f3c.json"))
    args = p.parse_args()
    args.work_dir = args.work_dir.resolve()
    args.original = args.original.resolve()
    if args.work_dir.is_relative_to(args.original) or args.original.is_relative_to(args.work_dir):
        p.error("Use a separate work directory")
    args.verify = args.action == "verify"
    args.primary_url = os.getenv("M3_PRIMARY_URL", "http://127.0.0.1:18000/v1")
    args.secondary_url = "http://offline.invalid/v1"
    args.session = os.getenv("M3_SESSION", "unknown")
    args.revision = os.getenv("M3_REVISION")
    if not args.verify and not args.revision:
        args.revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    os.umask(0o077)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    with (args.work_dir / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(execute(args))


if __name__ == "__main__":
    main()
