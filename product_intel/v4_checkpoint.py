"""Condition a single ledger transaction on one contiguous V4 input block."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from typing import Any

from geefox_actuator.models.events import utc_now_iso
from product_intel import v4_attempts as attempts
from product_intel.v4_jobs import (
    BLOCK, Conflict, Run, add_debt, check_scope, digest, encode, load_job, release_state,
    running, successor, verify_owner,
)
from product_intel.v4_windows import advance_stream, handoff, resolve, source_key, validate_source


@dataclass(frozen=True)
class Position:
    key: str
    rid: str
    dataset: str
    revision: int | str | None
    input_digest: str
    baseline: tuple | None
    after: Any
    skip: str | None = None
    cached: bool = False
    reproject: bool = False
    prior_failure: dict | None = None


@dataclass(frozen=True)
class Checkpoint:
    run: Run
    positions: tuple[Position, ...]
    source: Any = None
    observed_at: str | None = None
    scan_through: str | None = None  # last shared page ID, including other bindings

    @property
    def needed(self):
        """Keys to extract in first-occurrence order, once each."""
        if self.run.params["kind"] == "scan":
            return {}
        return {p.key: p for p in self.positions if not p.skip and not p.cached}

    def recheck(self):
        """Final authoritative read. A subsequent source write is a future scan's work."""
        params = self.run.params
        if params["kind"] == "scan" or (params["kind"] == "manifest" and not params["automatic"]):
            return self
        ids = list(dict.fromkeys(p.rid for p in self.positions))
        if not ids:
            return self
        observed_at = utc_now_iso()
        rows = self.source.read_emitted_ids(ids)
        validate_source(params["scope"], rows, ids)
        checked = []
        for p in self.positions:
            row = rows[p.rid]
            if p.skip == "manual" and input_digest(params, row) == p.input_digest:
                # A move in the fast cursor alone cannot reopen an exhausted input.
                checked.append(p)
                continue
            if params["kind"] != "manifest" and source_key(row) != p.after:
                if not params["scope"]["bindingId"]:
                    raise Conflict("Moved input has no binding for handoff")
                p = replace(p, skip="moved", cached=False)
            elif input_digest(params, row) != p.input_digest or row.get("sourceRevision") != p.revision:
                raise Conflict(f"Source changed: {p.key}")
            checked.append(p)
        return replace(self, positions=tuple(checked), observed_at=observed_at)


def input_digest(params, record):
    # Canonicalize the contract, but never reorder a source object's effective field sequence.
    raw = {k: record[k] for k in ("payload", "item", "text", "fieldTexts", "images",
                                 "expectedImageSha256ByIndex", "ruleId") if k in record}
    # Both bound URLs (in payload) and explicit images retain their order. Missing
    # and empty refs are equivalent, including for pre-existing successful rows.
    if record.get("cacheRefs"):
        raw["cacheRefs"] = digest(record["cacheRefs"])
    scope = params["scope"]
    if "bindings" in params["config"]:
        # Identical source evidence may arrive by explicit ID, window or callback.
        # Scope ownership does not change the input to M1.
        if params["kind"] == "manifest" and not params["automatic"]:
            from .v4_dispatch import select_binding
            scope = select_binding(params["config"]["bindings"], record["datasetName"], record.get("ruleId")) or {}
        scope = {key: scope.get(key) or [] for key in ("textFields", "imageFields")}
        raw = {k: v for k, v in raw.items() if k not in ("images", "text") or v}
    if params["config"].get("visualContractDigest"):
        if not raw.get("ruleId"):
            raw.pop("ruleId", None)
        expected = raw.pop("expectedImageSha256ByIndex", None)
        if expected:
            raw["expectedImageSha256ByIndex"] = digest({str(int(k)): v.strip() for k, v in expected.items()})
    return digest([digest(params["config"]), digest(scope), raw], ordered=True)


def versions(conn, profile_id, keys, *, visual=False):
    if not keys:
        return {}
    evidence = """, json_extract(trace_json,'$.visual.contractDigest') contract_digest,
        json_extract(trace_json,'$.visualEvidenceDigest') evidence_digest""" if visual else ""
    rows = conn.execute(f"""SELECT item_key,id,v4_row_version,source_dataset,source_record_id,
        source_revision,v4_input_digest,v4_seen_revision,v4_seen_digest,status,last_attempt_status,
        last_success_release_id,last_attempt_error,last_attempt_at, CASE WHEN last_attempt_status='failed' THEN (
            SELECT payload_json FROM pi_v4_inbox WHERE ticket_id='failure:' || pi_items.id AND part_no=0
        ) END AS failure_state {evidence} FROM pi_items WHERE profile_id=? AND item_key IS NOT NULL
        AND item_key!='' AND item_key IN ({','.join('?' for _ in keys)})""", [profile_id, *keys])
    return {r["item_key"]: r for r in rows}


def _position(params, record, key, row, after, release, failure):
    from product_intel.service import _record_matches_filter

    rid = record.get("id") or record.get("recordId") or ""
    dataset = record.get("datasetName") or record.get("sourceDataset") or params["scope"]["datasetName"]
    rev = record.get("sourceRevision")
    value = input_digest(params, record)
    skip = None
    cached = reproject = False
    trusted = params["config"].get("revisionType")
    if trusted and (trusted not in ("integer", "string") or
                    type(rev) is not (int if trusted == "integer" else str)):
        raise Conflict("Incomparable source revision")
    if not _record_matches_filter(record.get("payload"), params.get("recordFilter")):
        skip = "filtered"
    if row:
        if (row["source_dataset"] or "", row["source_record_id"] or "") != (dataset, rid):
            raise Conflict("Item key collision")
        seen = row["v4_seen_revision"]
        if trusted and seen is not None:
            previous = json.loads(seen)
            if type(previous) is not type(rev):
                raise Conflict("Revision type changed")
            if rev < previous:
                skip = "superseded"
        explicit = params["kind"] == "manifest" and not params["automatic"]
        if explicit and row["v4_seen_digest"] not in (None, value) and (not trusted or seen == encode(rev)):
            raise Conflict("Conflicting explicit input requires an authoritative source")
        if (not skip and failure and failure["inputDigest"] == value
                and failure["failureCount"] > attempts.RETRY_ROUNDS):
            skip = "manual"
        evidence = bool(not skip and not params["bypassCache"]
                      and row["status"] == row["last_attempt_status"] == "completed"
                      and row["v4_input_digest"] == row["v4_seen_digest"] == value
                      and seen == encode(rev))
        if params["config"].get("visualContractDigest"):
            evidence = (evidence and row["contract_digest"] == params["config"]["visualContractDigest"]
                        and bool(row["evidence_digest"]))
        cached = evidence and row["last_success_release_id"] == release[0]
        reproject = evidence and not cached
    return Position(key, rid, dataset, rev, value, tuple(row) if row else None, after, skip, cached, reproject, failure)


def prepare_block(store, run, records, *, source=None):
    """Call before extraction with the unconsumed page suffix (empty only at EOF)."""
    from product_intel.v4_ledger import build_v4_item_key

    params, cursor = run.params, run.cursor
    scope, kind = params["scope"], params["kind"]
    rows = records[:BLOCK]
    keys = []
    for record in rows:
        rid = record.get("id") or record.get("recordId")
        ds = record.get("datasetName") or record.get("sourceDataset") or scope["datasetName"]
        if not rid and (kind != "manifest" or params["automatic"] or not str(record.get("contentHash") or "").strip()):
            raise Conflict("Missing stable input identity")
        if kind != "manifest" or params["automatic"]:
            validate_source(scope, {rid: record}, [rid])
        keys.append(build_v4_item_key(source_dataset=ds, source_record_id=rid, content_hash=record.get("contentHash")))
    with store._borrow_readonly_conn() as conn:
        release = release_state(conn, run.profile_id, params["config"])
        current = versions(conn, run.profile_id, keys, visual="visualContractDigest" in params["config"])
        failures = {key: attempts.previous_failure(conn, row, params["streamKey"])
                    for key, row in current.items() if row["last_attempt_status"] == "failed" and row["v4_seen_digest"]}
    positions = []
    seen = {}
    remaining = cursor["remaining"]
    for i, (key, record) in enumerate(zip(keys, rows)):
        if remaining == 0:
            break
        if kind == "manifest":
            after = cursor["after"] + i + 1
        elif kind == "scan":
            after = record["id"]
        else:
            after = source_key(record)
        p = _position(params, record, key, current.get(key), after, release, failures.get(key))
        if key in seen and seen[key] != (p.input_digest, p.revision, p.dataset, p.rid):
            raise Conflict(f"Ambiguous duplicate: {key}")
        seen[key] = (p.input_digest, p.revision, p.dataset, p.rid)
        positions.append(p)
        if remaining is not None and not p.skip:
            remaining -= 1
    return Checkpoint(run, tuple(positions), source)


def _receipt_key(checkpoint):
    return digest([checkpoint.run.token, checkpoint.run.block, checkpoint.run.cursor["after"], checkpoint.scan_through,
                   [(p.after, p.key, p.input_digest, p.revision) for p in checkpoint.positions]])


def confirmation(conn, checkpoint):
    row = load_job(conn, checkpoint.run.job_id)
    cursor = json.loads(row["resume_cursor_json"])
    if cursor.get("receipt") == _receipt_key(checkpoint):
        return dict(committedItems=0, cursor=cursor, outcomes=cursor["outcomes"], replayed=True)
    return None


def validate(conn, checkpoint, profile_id, profile_version, release, items):
    run = checkpoint.run
    row = running(conn, run)
    params = json.loads(row["job_params_json"])
    cursor = json.loads(row["resume_cursor_json"])
    if row["profile_id"] != profile_id or run.profile_id != profile_id or cursor != run.cursor:
        raise Conflict("Stale checkpoint")
    for name, value in params.items():
        if name not in ("attempts", "redo", "redoInputs", "attemptCount", "failures", "requestCounts") and value != run.params.get(name):
            raise Conflict("Frozen job parameters changed")
    if len(checkpoint.positions) > BLOCK or not release or profile_version != params["config"]["profileVersion"]:
        raise Conflict("Invalid block or profile")
    check_scope(conn, params["scope"], automatic=params["automatic"])
    verify_owner(conn, run.job_id, params, cursor)
    actual = release_state(conn, profile_id, params["config"])
    if actual != [release.release_id, release.release_digest]:
        raise Conflict("Regroup against the current release")
    metadata = conn.execute("""SELECT key_encoding_version,lexicon_version,lexicon_manifest_sha256,
        equivalence_table_sha256 FROM pi_v4_release WHERE profile_id=? AND release_id=?""",
        (profile_id, release.release_id)).fetchone()
    if tuple(metadata) != (release.key_encoding_version, release.lexicon_version,
                           release.lexicon_manifest_sha256, release.equivalence_table_sha256):
        raise Conflict("Release metadata mismatch")
    pending = attempts.tickets(conn, run.job_id)
    if any(t.get("reason") for t in pending.values()):
        raise Conflict("Pause requested")
    current = {k: t for k, t in pending.items() if t["block"] == run.block}
    if any(c["status"] == "in_flight" for t in current.values() for c in t["calls"].values()):
        raise Conflict("Unresolved request")
    keys = [p.key for p in checkpoint.positions]
    latest = versions(conn, profile_id, keys, visual="visualContractDigest" in params["config"])
    for p in checkpoint.positions:
        stored = latest.get(p.key)
        if (tuple(stored) if stored else None) != p.baseline:
            raise Conflict(f"Local version changed: {p.key}")
        if p.cached and stored["last_success_release_id"] != actual[0]:
            raise Conflict("Cached projection changed")
    by_key = {}
    for entry in items:
        key = entry["itemKey"]
        if key in by_key:
            raise Conflict("Duplicate write for one item")
        by_key[key] = entry
    needed = checkpoint.needed
    for p in checkpoint.positions:
        if p.skip == "moved":
            by_key.pop(p.key, None)
    if by_key.keys() != needed.keys():
        raise Conflict("Results do not match the prepared inputs")
    for key, p in needed.items():
        entry = by_key[key]
        res = entry["result"]
        if (res.get("recordId") or "", res.get("sourceDataset") or "") != (p.rid, p.dataset):
            raise Conflict("Mismatched result identity")
        if not p.rid and p.key != "manual:" + str(res.get("contentHash") or "").strip():
            raise Conflict("Mismatched manual content key")
        if res.get("status") not in ("ok", "failed") or entry.get("inputDigest") != p.input_digest:
            raise Conflict("Invalid result or stale input digest")
        entry["sourceRevision"] = p.revision
    for ticket in current.values():
        for call in ticket["calls"].values():
            entry = by_key.get(call["itemKey"])
            if entry and call["status"] == "failed" and entry["result"]["status"] != "failed":
                raise Conflict("A recorded request failure cannot become a successful extraction")
    items[:] = by_key.values()
    return row, params, cursor, actual, current


def advance(conn, checkpoint, state, items, now):
    run = checkpoint.run
    row, params, cursor, release, current = state
    positions = checkpoint.positions
    kind, key = params["kind"], params["streamKey"]
    statuses = {e["itemKey"]: e["result"]["status"] for e in items}
    attempts.update_failures(conn, checkpoint, statuses, current, now)
    outcomes, missing = [], []
    for pos in positions:
        if pos.skip == "moved":
            missing.append(pos)
        if pos.skip == "manual":
            status = "manual"
        elif kind == "scan":
            status = "matched" if pos.cached else "difference"
            if not pos.cached:
                missing.append(pos)
        else:
            status = pos.skip or ("cached" if pos.cached else statuses[pos.key])
        outcomes.append(status)
        if key and (kind != "manifest" or params["automatic"]):
            if status in ("cached", "matched", "ok"):
                resolve(conn, key, pos, now, checkpoint.observed_at or params["started"])
            elif status == "failed":
                add_debt(conn, params["scope"], pos.rid, params["rootJobId"], now,
                         reason="failed", input_digest=pos.input_digest)
            elif status == "manual":
                # A concurrent job may have exhausted this input after this scan began.
                root = params["rootJobId"]
                debt = conn.execute("""SELECT 1 FROM pi_v4_inbox WHERE stream_key=? AND record_id IS NOT NULL AND record_id=?
                    AND kind='debt' AND (+created_at<=? OR +round_id=?) LIMIT 1""",
                    (key, pos.rid, params.get("started", now), root)).fetchone()
                if not debt:
                    add_debt(conn, params["scope"], pos.rid, root, now, reason="failed",
                             input_digest=pos.input_digest, round_id=root)
    handoffs = handoff(conn, params, missing, now)
    hits, failed = outcomes.count("cached"), outcomes.count("failed")
    succeeded = outcomes.count("ok") + hits
    processed = succeeded + failed
    skipped = len(positions) - processed if kind != "scan" else 0
    if cursor["remaining"] is not None:
        cursor["remaining"] -= processed
        if cursor["remaining"] < 0:
            raise Conflict("Limit exceeded")
    for name, delta in dict(scanned=len(positions), processed=processed, succeeded=succeeded, failed=failed,
                            skipped=skipped, cacheHits=hits, differences=len(missing), handoffs=handoffs).items():
        cursor[name] += delta
    cursor["manual"] = cursor.get("manual", 0) + outcomes.count("manual")
    if positions:
        cursor["after"] = positions[-1].after
    if kind == "scan" and checkpoint.scan_through is not None:
        cursor["after"] = checkpoint.scan_through
    high = params["count"] if kind == "manifest" else params["high"]
    if kind == "manifest" and (cursor["after"] > high or (not positions and cursor["after"] != high)):
        raise Conflict("Manifest cursor mismatch")
    eof = (not positions and checkpoint.scan_through is None) or cursor["after"] == high or cursor["remaining"] == 0
    cursor.update(eof=eof, block=run.block, release=release, outcomes=outcomes, receipt=_receipt_key(checkpoint))
    discarded = {p.key for p in positions if p.skip}
    attempts.archive(conn, params, current, committed=True, discarded=discarded)
    advance_stream(conn, run, cursor, now)
    seal = params["failures"] >= 256 and not eof and not attempts.tickets(conn, run.job_id)
    if eof and attempts.tickets(conn, run.job_id):
        raise Conflict("Drain speculative requests before EOF")
    status = "running"
    if eof:
        status = "failed" if cursor["failed"] and not cursor["succeeded"] else "completed"
    if seal:
        status = "paused"
        cursor["reason"] = "segment"
    used_images = 0
    for entry in items:
        calls = entry["result"].get("calls") or {}
        used_images += int(bool(calls.get("calls4bImage") or calls.get("calls9bVisual")))
        for name, count in calls.items():
            cursor[name] = cursor.get(name, 0) + count
    cursor["imageTriggeredCount"] = cursor.get("imageTriggeredCount", 0) + used_images
    updated = conn.execute("""UPDATE pi_jobs SET processed=processed+?,succeeded=succeeded+?,failed=failed+?,
        image_triggered_count=image_triggered_count+?,
        skipped_count=skipped_count+?,cache_hit_count=cache_hit_count+?,resume_cursor_json=?,job_params_json=?,
        status=?,finished_at=?,v4_run_token=? WHERE id=? AND v4_run_token=? AND status='running'
        AND cancel_requested=0 AND resume_cursor_json=?""",
        (processed, succeeded, failed, used_images, skipped, hits, encode(cursor), encode(params), status,
         now if eof or seal else None, None if eof or seal else run.token, run.job_id, run.token,
         row["resume_cursor_json"]))
    if updated.rowcount != 1:
        raise Conflict("Concurrent checkpoint")
    result = dict(cursor=cursor, outcomes=outcomes)
    if seal:
        result["nextJobId"] = successor(conn, run.job_id, params["config"])
    return result
