"""A single isolated service instance per cold segment. Resume from its durable jobs."""

import asyncio
import json
import shutil
import signal
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import patch

from geefox_actuator.models.events import utc_now_iso

from backend.store import DesktopStore
from product_intel import v4_jobs as jobs
from product_intel import v4_windows as windows
from product_intel.replay_bundle import ReplayBundle
from product_intel.service import ProductIntelService, extract_text_and_images_from_record
from product_intel.v4_attempts import RETRY_ROUNDS, manual_review
from product_intel.v4_dispatch import auto_scope
from product_intel.v4_engine import bind_visual_bundle
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import load_m2_release
from product_intel.v4_profile import import_v4_bundle_to_store
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10

from .evidence import DEBT_QUERY
from .source import DATASETS, LimitedSource, TimedSource, ids_hash, read, save, sha
from .trace import Trace, observe, size
from .visual import run_visual

RELEASE = "9198399ff76d3c65aae29520fa2a78c8687ba7e6caaa8fc26454dcd143608f5e"
MODELS = {"9B": "tencent/WeMM-Ecom-9B-FP8", "4B": "Qwen/Qwen3-VL-4B-Instruct-FP8"}


class Paused(Exception):
    pass


class FixtureSource(DesktopStore):
    def _emitted_scope(self, dataset_name, rule_id, excluded_rules=()):
        clauses, params = super()._emitted_scope(dataset_name, rule_id, excluded_rules)
        clauses.append("id IN (" + ",".join("?" for _ in self.ids) + ")")
        return clauses, [*params, *self.ids]


def bootstrap(svc, args, models):
    store = svc.store
    if not store.list_profiles():
        profile, compiled = import_v4_bundle_to_store(store, read(args.profile_json), import_vocab=False)
        release = load_m2_release(args.m2_release, profile=compiled)
        if release.release_digest != RELEASE:
            raise ValueError("Expected rel_m2_309_cand_v1")
        commit_v4_chunk(
            store,
            profile_id=profile["id"],
            profile_version=compiled.profile_version,
            items=[],
            m2_release=release,
            seed_declared_groups=True,
        )
        for b in store.list_bindings():
            store.update_binding(b["id"], dict(autoTrigger=b["datasetName"] in DATASETS))
    pid = store.list_profiles()[0]["id"]
    with jobs.write(store) as db:
        db.execute("UPDATE pi_profiles SET maintenance_job_id=NULL WHERE maintenance_job_id='m3-capacity-lock'")
    store.update_settings(
        dict(
            engineMode="v4",
            defaultModel=dict(model=models["9B"], baseUrl=args.primary_url),
            advancedModel=dict(model=models["4B"], enabled=True, enableThinking=False, baseUrl=args.secondary_url),
        )
    )
    return pid


def chunks(rows, n=256):
    for start in range(0, len(rows), n):
        yield rows[start : start + n]


class Segment:
    trace_type = Trace

    def __init__(self, name, plan, folder, args, allowed_ids, concurrency, *, source=None):
        self.name, self.folder, self.args = name, folder, args
        self.rows = plan["records"]
        self.ids = [r["id"] for r in self.rows] or allowed_ids
        if ids_hash(self.ids) != plan["order_sha256"] or not set(self.ids) <= set(allowed_ids):
            raise ValueError("Frozen order or allowed scope mismatch")
        self.log = self.trace_type(folder)
        self.n = concurrency
        self.log("setup", segment=name)
        if source is not None:
            base = source
        elif args.fixture:
            base = FixtureSource(args.fixture)
            base.ids = self.ids
        else:
            base = LimitedSource(self.ids, self.log)
        self.source = TimedSource(base, self.log)
        self.started = asyncio.Event()
        self.stop = False
        self.locked = False
        self.svc = ProductIntelService(folder / "store", desktop_store=self.source)
        self.store = self.svc.store
        self.scheduler = self.svc.v4
        self.commit = self.scheduler._commit
        self.path = folder / args.record_db

    def query(self, sql, params=()):
        with self.store._borrow_readonly_conn() as db:
            return [dict(r) for r in db.execute(sql, params)]

    def check(self):
        if self.scheduler.pool.outage or self.stop:
            raise Paused(self.scheduler.pool.outage or "signal")

    def interrupt(self):
        self.stop = True
        self.scheduler.pool.interrupt("operator_pause")
        self.log("interrupt", reason="signal")

    async def committed(self, cp, entries):
        if self.stop:
            raise jobs.Conflict("Operator pause")
        if self.name == "interrupt" and not (self.folder / "interrupted.json").exists() and cp.run.block >= 2:
            save(self.folder / "interrupted.json", dict(t=time.time(), after=cp.run.cursor["after"]))
            self.log("interrupt", reason="planned", job=cp.run.job_id, cursor=cp.run.cursor)
            self.scheduler.pool.interrupt("planned_session_change")
            raise jobs.Conflict("Session change")
        if self.name == "insert" and not self.locked and cp.run.params["kind"] == "backfill":
            self.locked = True
            with jobs.write(self.store) as db:
                db.execute("UPDATE pi_profiles SET maintenance_job_id='m3-capacity-lock' WHERE id=?", (self.pid,))
            self.log("maintenance_begin")
            asyncio.get_running_loop().call_later(self.args.maintenance, self.unlock)
        result = await self.commit(cp, entries)
        self.started.set()
        return result

    def unlock(self):
        with jobs.write(self.store) as db:
            db.execute("UPDATE pi_profiles SET maintenance_job_id=NULL WHERE maintenance_job_id='m3-capacity-lock'")
        self.log("maintenance_end")

    def leaves(self):
        return self.query("""SELECT id,status,v4_kind,resume_cursor_json,error_message,
            json_extract(job_params_json,'$.automatic') automatic FROM pi_jobs
            WHERE v4_kind IS NOT NULL AND v4_next_job_id IS NULL ORDER BY created_at,id""")

    async def resume(self):
        if self.name != "scan" and self.leaves():
            start = time.monotonic()
            if not await self.scheduler.pool.probe(self.scheduler.pool.model):
                raise Paused("Endpoint unavailable before resume")
            self.log("ready", elapsed=time.monotonic() - start)
        self.scheduler.orphans.update(r["id"] for r in jobs.active_jobs(self.store) if r["status"] == "running")
        self.scheduler.recover()
        for row in self.leaves():
            cursor = json.loads(row["resume_cursor_json"])
            if cursor.get("eof"):
                continue
            self.log("resume", job=row["id"], cursor=cursor, status=row["status"])
            if row["status"] == "queued":
                await self.scheduler.run(row["id"], True)
            else:
                await self.svc.resume_job(row["id"], wait_for_completion=True)
            self.check()
        self.check_jobs()

    def check_jobs(self):
        self.check()
        for row in self.leaves():
            if not json.loads(row["resume_cursor_json"]).get("eof"):
                raise Paused(f"{row['id']}: {row['status']} {row['error_message']}")

    def archived(self):
        for row in self.query("""SELECT id, job_params_json FROM pi_jobs WHERE v4_kind IS NOT NULL
                                 AND json_type(job_params_json,'$.attempts')='object'"""):
            for key, call in json.loads(row["job_params_json"])["attempts"].items():
                yield row["id"], key, call

    async def backfill(self, datasets):
        existing = {
            r["ds"]
            for r in self.query("""SELECT json_extract(job_params_json,'$.scope.datasetName') ds
            FROM pi_jobs WHERE v4_kind='backfill'""")
        }

        async def launch(ds):
            self.check()
            return await self.svc.start_dataset_batch(
                profile_id=self.pid,
                dataset_name=ds,
                limit=0,
                baseline=True,
                engine="v4",
                wait_for_completion=True,
                concurrency=self.n,
            )

        # Independent binding cursors compete for the same four blocks and model slots.
        await asyncio.gather(*(launch(ds) for ds in datasets if ds not in existing))
        self.check()

    async def drain_inbox(self):
        # The capacity harness controls the scan clock explicitly. Admit using the same
        # durable claims as Scheduler._poll_profile without also starting untimed rounds.
        while True:
            self.check()
            admitted = []
            for _ in range(4):
                jid = jobs.admit_next(self.store, self.pid, self.config)
                if not jid:
                    break
                self.log("admit", job=jid)
                admitted.append(self.scheduler.launch(jid))
            if not admitted:
                return
            await asyncio.gather(*admitted)

    def enqueue(self, batch):
        self.check()
        start = time.monotonic()
        rows = self.source.read_emitted_ids([r["id"] for r in batch])
        groups = defaultdict(list)
        for entry in batch:
            r = rows[entry["id"]]
            groups[r["datasetName"], r["ruleId"]].append(r)
        for (ds, rule), records in groups.items():
            ids = [r["id"] for r in records]
            with patch.object(self.scheduler, "notify"):
                tickets = self.svc.on_records_persisted(
                    dataset_name=ds, rule_id=rule, record_ids=ids, items=[r["payload"] for r in records]
                )
            if len(tickets) != 1:
                raise ValueError("Callback not received")
            self.log("inbox", ids=ids, job=tickets[0], source="callback", elapsed=time.monotonic() - start)
            start = time.monotonic()

    async def incremental(self, rows):
        received = {
            r["record_id"]
            for r in self.query("""SELECT record_id FROM pi_v4_inbox
            WHERE kind IN ('debt','resolved') AND json_extract(payload_json,'$.reason')='arrival'""")
        }
        pending = [r for r in rows if r["id"] not in received]
        if self.name == "daily" and pending:
            # Preserve bursts and relative interarrival gaps, with explicit time compression.
            first = datetime.fromisoformat(pending[0]["arrival"])
            duration = (datetime.fromisoformat(pending[-1]["arrival"]) - first).total_seconds()
            scale = max(1, duration / self.args.arrival_seconds)
            self.log("cadence", first=first.isoformat(), span=duration, scale=scale)
            begin = time.monotonic()
            batches = defaultdict(list)
            for r in pending:
                offset = (datetime.fromisoformat(r["arrival"]) - first).total_seconds() / scale
                batches[int(offset * 10)].append(r)
            worker = None
            try:
                for tick, batch in batches.items():
                    await asyncio.sleep(max(0, begin + tick / 10 - time.monotonic()))
                    for page in chunks(batch):
                        self.enqueue(page)
                    if not worker or worker.done():
                        if worker:
                            await worker
                        worker = asyncio.create_task(self.drain_inbox())
            finally:
                if worker:
                    await worker
        elif pending:
            for batch in chunks(pending):
                self.enqueue(batch)
        await self.drain_inbox()

    async def catchup(self):
        for scope in self.scopes:
            self.check()
            jid = windows.start_window(
                self.store, self.source, scope, self.config, kind="catchup", concurrency=self.n
            )
            if jid:
                await self.scheduler.run(jid, True)

    async def scan(self, number, *, planned_start=None):
        datasets = tuple(sorted(s["datasetName"] for s in self.scopes))
        # A prior process may have stopped between claims. Finish missing scopes
        # against the same J and s, preserving earlier commits and the gap.
        statefile = self.folder / f"round-{number}.json"
        if statefile.exists():
            state = read(statefile)
        else:
            start = utc_now_iso()
            state = dict(start=start)
            if planned_start is not None:
                state["deviation"] = dict(
                    planned_start=planned_start, actual_start=start, ref=self.args.deviation_ref,
                    revision=self.args.revision,
                )
                print(f"scan {number} start now {start} ref={self.args.deviation_ref}", flush=True)
            self.log("scan_start", number=number, datasets=datasets, **state)
            state["bound"] = self.source.emitted_window(dataset_name=datasets, by_id=True)
            save(statefile, state)
        if state.get("end"):
            return state
        start, bound = state["start"], state["bound"]
        claimed = {
            r["ds"]
            for r in self.query(
                """SELECT json_extract(job_params_json,'$.scope.datasetName') ds
            FROM pi_jobs WHERE v4_kind='scan' AND json_extract(job_params_json,'$.started')=?""",
                (start,),
            )
        }
        current = []
        for scope in self.scopes:
            if scope["datasetName"] not in claimed:
                jid = windows.start_window(
                    self.store, self.source, scope, self.config, kind="scan", force=True, scan_bound=(start, bound)
                )
                if not jid:
                    raise ValueError("Scan not admitted")
                current.append(jid)
        if current:
            try:
                await self.scheduler._scan(current, datasets, self.config)
            except jobs.Conflict:
                self.check()
                raise
        self.check_jobs()
        totals = self.query(
            """SELECT payload_json FROM pi_v4_inbox WHERE kind IN ('scanned','settled')
            AND json_extract(payload_json,'$.start')=?""",
            (start,),
        )
        if len(totals) != len(self.scopes):
            raise ValueError("Incomplete scan")
        state.update(end=utc_now_iso(), scopes=[json.loads(r["payload_json"]) for r in totals])
        self.log("scan_end", number=number, **state)
        save(statefile, state)
        return state

    def controlled_source(self, local):
        ds = self.rows[0]["ds"]
        self.scopes = [s for s in self.scopes if s["datasetName"] == ds]
        self.svc.desktop_store = self.source = TimedSource(local, self.log)

    def _mutate_image_payload(self, ds, target_rid, all_rows):
        """Mutate image URL order or URL list using ONLY valid URLs from the allowed controlled set."""
        binding = self.profile.bindings_by_dataset.get(ds) or {}
        image_fields = list(binding.get("imageFields") or ["image_url"])
        target_payload = json.loads(json.dumps(all_rows[target_rid]["payload"]))
        _, target_imgs = extract_text_and_images_from_record(target_payload, text_fields=["title"], image_fields=image_fields)

        # Collect distinct valid URLs from the controlled set (never fabricate unreachable external URLs).
        other_urls = []
        for rid, row in all_rows.items():
            if rid == target_rid:
                continue
            _, imgs = extract_text_and_images_from_record(row["payload"], text_fields=["title"], image_fields=image_fields)
            for u in imgs:
                if u and u not in target_imgs and u not in other_urls:
                    other_urls.append(u)

        if len(target_imgs) >= 2:
            swapped = [target_imgs[1], target_imgs[0], *target_imgs[2:]]
            for f in image_fields:
                target_payload.pop(f, None)
            list_field = "image_urls" if "image_urls" in image_fields else image_fields[0]
            target_payload[list_field] = swapped
            return target_payload, "order_swapped"
        if len(target_imgs) == 1 and other_urls:
            if "image_urls" in image_fields:
                for f in image_fields:
                    target_payload.pop(f, None)
                target_payload["image_urls"] = [other_urls[0], target_imgs[0]]
                return target_payload, "url_and_order_changed"
            target_payload[image_fields[0]] = other_urls[0]
            return target_payload, "url_replaced"
        if target_imgs:
            for f in image_fields:
                target_payload.pop(f, None)
            return target_payload, "url_removed"
        if other_urls:
            target_payload[image_fields[0]] = other_urls[0]
            return target_payload, "url_added"
        return target_payload, "unchanged"

    async def cycle(self):
        # Only the isolated SQLite copy changes. Changing rule identity under a wildcard
        # binding changes the input digest without changing any model prompt or payload.
        local = DesktopStore(self.folder / "controlled")
        ds = self.rows[0]["ds"]
        with closing(local._connect()) as db:
            count = db.execute("SELECT count(*) AS n FROM emitted_records").fetchone()["n"]
            if not count:
                for batch in chunks(self.ids):
                    rows = self.source.read_emitted_ids(batch)
                    for rid in batch:
                        r = rows[rid]
                        db.execute(
                            """INSERT INTO emitted_records(id,run_id,rule_id,rule_name,node_id,
                            dataset_name,record_index,payload_json,deliveries_json,emitted_at,cache_refs_json)
                            VALUES(?,'run','old','name','node',?,?,?,'[]',?,?)""",
                            (
                                rid,
                                ds,
                                self.ids.index(rid),
                                json.dumps(r["payload"], ensure_ascii=False),
                                r["emittedAt"],
                                json.dumps(r["cacheRefs"], ensure_ascii=False),
                            ),
                        )
                db.execute("UPDATE emitted_records SET dataset_name='held' WHERE id=?", (self.ids[0],))
                db.commit()
        self.controlled_source(local)
        await self.resume()
        await self.backfill([ds])
        if not (self.folder / "round-1.json").exists():
            await self.retry()
        await self.scan(1)
        await self.drain_inbox()
        with closing(local._connect()) as db:
            if db.execute("SELECT 1 FROM emitted_records WHERE dataset_name='held'").fetchone():
                if self.is_visual and len(self.ids) >= 6:
                    # M4 §11.4 controlled experiment: missed-callback insert, rewrite,
                    # cacheRefs change, and image URL/order change committed atomically.
                    all_rows = {}
                    for page in chunks(self.ids[1:]):
                        all_rows.update(self.source.read_emitted_ids(page))
                    binding = self.profile.bindings_by_dataset.get(ds) or {}
                    image_fields = list(binding.get("imageFields") or ["image_url"])
                    img_target = self.ids[3]
                    for cand_rid in self.ids[3:]:
                        _, cimgs = extract_text_and_images_from_record(
                            all_rows[cand_rid]["payload"], text_fields=["title"], image_fields=image_fields
                        )
                        if len(cimgs) >= 2:
                            img_target = cand_rid
                            break
                    else:
                        for cand_rid in self.ids[3:]:
                            _, cimgs = extract_text_and_images_from_record(
                                all_rows[cand_rid]["payload"], text_fields=["title"], image_fields=image_fields
                            )
                            if cimgs:
                                img_target = cand_rid
                                break
                    cache_rid = self.ids[2]
                    old_refs = list(all_rows[cache_rid].get("cacheRefs") or [])
                    new_refs = [*old_refs, dict(key="m4-cycle-cache-v2", seq=len(old_refs) + 1)]
                    mutated_payload, img_kind = self._mutate_image_payload(ds, img_target, all_rows)
                    db.execute(
                        """UPDATE emitted_records SET dataset_name=?,rule_id='new',emitted_at='2000-01-01'
                                  WHERE id IN (?,?)""",
                        (ds, self.ids[0], self.ids[1]),
                    )
                    db.execute(
                        """UPDATE emitted_records SET cache_refs_json=?,emitted_at='2000-01-01' WHERE id=?""",
                        (json.dumps(new_refs, ensure_ascii=False), cache_rid),
                    )
                    db.execute(
                        """UPDATE emitted_records SET payload_json=?,emitted_at='2000-01-01' WHERE id=?""",
                        (json.dumps(mutated_payload, ensure_ascii=False), img_target),
                    )
                    db.commit()
                    source_commit_t = time.time()
                    self.log(
                        "injection",
                        inserted=self.ids[0],
                        rewritten=self.ids[1],
                        cache_refs_changed=cache_rid,
                        image_changed=img_target,
                        image_mutation_kind=img_kind,
                        targets=[self.ids[0], self.ids[1], cache_rid, img_target],
                        source_commit_t=source_commit_t,
                        callback=False,
                        source="controlled_sqlite_commit",
                    )
                else:
                    db.execute(
                        """UPDATE emitted_records SET dataset_name=?,rule_id='new',emitted_at='2000-01-01'
                                  WHERE id IN (?,?)""",
                        (ds, *self.ids[:2]),
                    )
                    db.commit()
                    self.log(
                        "injection",
                        inserted=self.ids[0],
                        rewritten=self.ids[1],
                        callback=False,
                        source="controlled_sqlite_commit",
                    )
        await self.scan(2)
        await self.drain_inbox()
        if self.is_visual and len(self.ids) >= 6:
            await self.retry()
            # Controlled identical duplicate callback notification on already-settled records.
            # Must hit cache 100% with zero new model calls and zero new image fetches.
            settled_rows = self.query(
                """SELECT source_record_id FROM pi_items
                   WHERE source_record_id IN (?,?) AND last_attempt_status='completed'""",
                (self.ids[1], self.ids[2]),
            )
            dup_ids = [r["source_record_id"] for r in settled_rows]
            if dup_ids and not (self.folder / "dup-notified.json").exists():
                before_calls = sum(
                    json.loads(r["job_params_json"]).get("attemptCount", 0)
                    for r in self.query("SELECT job_params_json FROM pi_jobs WHERE v4_kind IS NOT NULL")
                )
                dup_records = self.source.read_emitted_ids(dup_ids)
                tickets = []
                groups = defaultdict(list)
                for rid in dup_ids:
                    r = dup_records[rid]
                    groups[r["datasetName"], r["ruleId"]].append(r)
                for (gds, grule), recs in groups.items():
                    with patch.object(self.scheduler, "notify"):
                        t_ids = self.svc.on_records_persisted(
                            dataset_name=gds,
                            rule_id=grule,
                            record_ids=[r["id"] for r in recs],
                            items=[r["payload"] for r in recs],
                        )
                    tickets.extend(t_ids)
                await self.drain_inbox()
                after_calls = sum(
                    json.loads(r["job_params_json"]).get("attemptCount", 0)
                    for r in self.query("SELECT job_params_json FROM pi_jobs WHERE v4_kind IS NOT NULL")
                )
                cache_hits = sum(
                    (self.store.get_job(tid) or {}).get("cacheHitCount", 0) for tid in tickets
                )
                dup_info = dict(
                    ids=dup_ids,
                    tickets=tickets,
                    cache_hits=cache_hits,
                    new_attempt_calls=after_calls - before_calls,
                    passed=cache_hits == len(dup_ids) and after_calls == before_calls,
                )
                save(self.folder / "dup-notified.json", dup_info)
                self.log("duplicate_notification", **dup_info)

    async def workload(self):
        if self.name == "cycle":
            await self.cycle()
            return
        await self.resume()
        if self.name == "scan":
            override = self.args.scan_start_now
            previous = None
            for i in range(1, self.args.rounds + 1):
                planned_start = None
                if previous and self.args.scan_interval and not (self.folder / f"round-{i}.json").exists():
                    due = datetime.fromisoformat(previous["start"]).timestamp() + self.args.scan_interval
                    self.log("scan_due", number=i, due=due)
                    print(f"scan {i} due {datetime.fromtimestamp(due).astimezone().isoformat()} (CPU only)", flush=True)
                    if override:
                        planned_start = datetime.fromtimestamp(due, UTC).isoformat()
                    else:
                        while time.time() < due:
                            self.check()
                            await asyncio.sleep(min(1, max(0, due - time.time())))
                previous = await self.scan(i, planned_start=planned_start)
                # A retry of the same approval must not advance another round.
                if previous.get("deviation", {}).get("ref") == self.args.deviation_ref:
                    override = False
            return
        if self.name == "visual":
            if self.is_visual:
                raise ValueError("Legacy M3 visual probe segment is disabled in M4 v4.2")
            if not await run_visual(self.svc, self.profile, self.rows, self.log, self.n):
                raise Paused("V endpoint unavailable")
        elif self.name in ("consistency", "interrupt"):
            if not self.leaves():
                records = {}
                for batch in chunks(self.ids):
                    records.update(self.source.read_emitted_ids(batch))
                items_payload = []
                for rid in self.ids:
                    rec = records[rid]
                    item_obj = dict(
                        recordId=rid,
                        sourceDataset=rec["datasetName"],
                        ruleId=rec["ruleId"],
                        item=rec["payload"],
                        cacheRefs=rec["cacheRefs"],
                    )
                    for extra_k in ("text", "images", "expectedImageSha256ByIndex"):
                        if extra_k in rec:
                            item_obj[extra_k] = rec[extra_k]
                    items_payload.append(item_obj)
                await self.svc.process_batch(
                    profile_id=self.pid,
                    engine="v4",
                    concurrency=self.n,
                    items=items_payload,
                )
        elif self.name in ("daily", "stress"):
            await self.incremental(self.rows)
        elif self.name == "burst":
            await self.catchup()
        elif self.name == "insert":
            main = max(self.scopes, key=lambda s: sum(r["ds"] == s["datasetName"] for r in self.rows))
            ds = main["datasetName"]
            others = [r for r in self.rows if r["ds"] != ds]
            if not others:
                raise ValueError("Need two datasets for mid-backfill insertion")
            bg = asyncio.create_task(self.backfill([ds]))
            while not bg.done() and not self.started.is_set():
                await asyncio.sleep(0.01)
            self.log("insertion", backlog_active=not bg.done(), count=len(others))
            try:
                await self.incremental(others)
            finally:
                await bg
        else:
            await self.backfill(sorted({r["ds"] for r in self.rows}))
        self.check_jobs()

    def retry_round(self):
        # 348f028 wrote this marker after enqueueing its single retry.
        legacy = int((self.folder / "retry.json").exists())
        row = self.query("""SELECT MAX(json_extract(payload_json,'$.meta.retry.round')) n
            FROM pi_v4_inbox WHERE kind IN ('queued','input') AND part_no=0""")[0]
        return max(legacy, row["n"] or 0)

    def queue_retries(self, failed, number):
        previous = {}
        for _, ref, call in self.archived():
            if call["committed"] and call["status"] == "failed":
                key = (call["itemKey"], call["inputDigest"])
                if key not in previous or call["finishedAt"] > previous[key][1]["finishedAt"]:
                    previous[key] = ref, call
        groups = defaultdict(list)
        for row in failed:
            groups[row["source_dataset"]].append(row)
        scopes = {s["datasetName"]: s for s in self.scopes}
        # All tickets and the round number become durable together. Resume drains
        # these tickets before considering another round, even after a hard exit.
        with jobs.write(self.store) as db:
            for dataset, group in groups.items():
                for batch in chunks(group):
                    refs = {}
                    for position, row in enumerate(batch, 1):
                        key = row["item_key"]
                        last = previous.get((key, row["v4_seen_digest"]))
                        if last:
                            ref, call = last
                            refs[jobs.digest([position, key, call["step"], call["ordinal"]])] = ref
                    jobs.enqueue(
                        db,
                        scopes[dataset],
                        [r["id"] for r in batch],
                        automatic=True,
                        concurrency=self.n,
                        retry=dict(round=number, references=refs),
                    )

    async def retry(self):
        await self.drain_inbox()
        self.check_jobs()
        # The controlled baseline and the injected version have independent budgets.
        # Legacy repairs have only the harness round marker.
        for number in range(1, RETRY_ROUNDS + 1):
            failed = self.query("""SELECT i.source_record_id id, i.source_dataset, i.item_key, i.v4_seen_digest
                FROM pi_items i LEFT JOIN pi_v4_inbox f ON f.ticket_id='failure:' || i.id AND f.part_no=0
                WHERE i.last_attempt_status='failed' AND COALESCE(json_extract(f.payload_json,'$.failureCount'),?)=?
                ORDER BY i.source_dataset, i.source_record_id""", (self.retry_round() + 1, number))
            if not failed:
                continue
            self.log("retry", round=number, ids=[r["id"] for r in failed])
            self.queue_retries(failed, number)
            await self.drain_inbox()
            self.check_jobs()
            self.log("retry_end", round=number)

    def _open_bundle(self):
        partials = sorted(self.folder.glob("part-*.db"))
        if self.is_visual:
            if self.path.exists():
                # Hard-exit / crash recovery: preserve an immutable forensic snapshot
                # of the raw unsealed SQLite bundle before continuing attempts.
                crash_no = len(list(self.folder.glob("crash-part-*.db"))) + 1
                backup = self.folder / f"crash-part-{crash_no:04d}.db"
                with closing(sqlite3.connect(str(self.path))) as src, closing(sqlite3.connect(str(backup))) as dst:
                    src.backup(dst)
                self.log("crash_recovery", backup=backup.name, backup_sha256=sha(backup))
                bundle = ReplayBundle.open_for_record(self.path)
            elif partials:
                # 3A ReplayBundle protocol: verify the sealed partial and fork a fresh writable copy,
                # keeping the original partial bundle, all attempts and uncommitted prefixes intact.
                with closing(ReplayBundle.open_readonly(partials[-1], verify=True)) as ro:
                    if "visual_run" in ro.manifest:
                        bundle = ro.resume_visual_recording(self.path)
                    else:
                        tmp = self.folder / "resume.tmp"
                        shutil.copyfile(partials[-1], tmp)
                        tmp.replace(self.path)
                        bundle = ReplayBundle.open_for_record(self.path)
            else:
                bundle = ReplayBundle.open_for_record(self.path)
            if self.name != "scan":
                bind_visual_bundle(bundle, self.profile, self.release, self.settings, images=True)
            return bundle
        if partials and not self.path.exists():
            tmp = self.folder / "resume.tmp"
            shutil.copyfile(partials[-1], tmp)
            tmp.replace(self.path)
        return ReplayBundle.open_for_record(self.path)

    def seal(self, bundle, paused):
        db = bundle._open_rw()
        observed = {r[0]: r[1] for r in db.execute("SELECT record_id,attempt_id FROM record_commits")}
        expected = [] if self.name == "scan" else self.ids
        if not paused and set(expected) != set(observed):
            raise ValueError(f"v2 manifest mismatch {len(expected)} expected, {len(observed)} observed")
        order = [rid for rid in expected if rid in observed]
        if self.is_visual and bundle.visual_run is not None:
            manifest = bundle.seal_manifest(
                expected_record_ids=order,
                extra=dict(
                    part=self.log.part,
                    partial=paused,
                    attempts=observed,
                    protocol="m4_v4.2",
                    config_digest_jobs=jobs.digest(self.config),
                ),
            )
        else:
            manifest = bundle.seal_manifest(
                expected_record_ids=order,
                models=MODELS,
                config_digest=jobs.digest(self.config),
                prep_params=self.profile.pixel_params,
                switches=dict(engine="v4", strict=True, images=True, secondary=True, visual=self.name == "visual"),
                extra=dict(part=self.log.part, partial=paused, attempts=observed),
            )
        self.log("sealed", **manifest)
        if paused:
            # Keep the sealed partial intact. Resume uses ReplayBundle.resume_visual_recording
            # for v4.2 (or copy-on-resume for v4.1), preserving every attempt and prefix.
            bundle.close()
            self.path.rename(self.folder / f"part-{self.log.part:04d}.db")

    async def run(self):
        log = self.log
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.interrupt)
        self.pid = bootstrap(self.svc, self.args, MODELS)
        self.profile, self.release, self.config, self.settings = self.scheduler.context(self.pid)
        self.is_visual = self.profile.visual_contract is not None
        # V4.2 calibrates job concurrency under the service's shared endpoint limits.
        model_slots = self.scheduler.pool.MODEL_SLOTS if self.is_visual else self.n
        log(
            "open",
            segment=self.name,
            concurrency=self.n,
            model_slots=model_slots,
            protocol="m4_v4.2" if self.is_visual else "m3_v4.1",
            schema_version=self.profile.schema_version,
            planning_release=self.release.release_id,
            planning_release_digest=self.release.release_digest,
            models=MODELS,
            session=self.args.session,
            revision=self.args.revision,
            primary=self.args.primary_url,
            secondary=self.args.secondary_url,
            free=shutil.disk_usage(self.folder).free,
            **log.disk(self.store),
        )
        bindings = self.config["bindings"]
        self.scopes = [auto_scope(b, bindings) for b in bindings if b["autoTrigger"]]
        bundle = self._open_bundle()
        log.observe_bundle(bundle)
        try:
            with observe(self.svc, bundle, log, model_slots, self.committed):
                log("begin", **log.disk(self.store))
                try:
                    repair = self.folder / "repair.json"
                    retrying = self.name not in ("cycle", "scan", "visual") and self.retry_round()
                    if retrying or repair.exists():
                        if repair.exists() and jobs.digest(self.config) != read(repair)["config"]:
                            raise ValueError("Repair extraction configuration changed")
                        if self.name == "cycle":
                            self.controlled_source(DesktopStore(self.folder / "controlled"))
                        await self.resume()
                    else:
                        await self.workload()
                    if self.name not in ("scan", "visual"):
                        await self.retry()
                finally:
                    await self.svc.close()
                    for job, ref, call in self.archived():
                        if ref not in self.log.archived:
                            self.log("archive", job=job, ref=ref, call=call)
                log("end", **log.disk(self.store))
            self.seal(bundle, False)
            failed = self.query("SELECT source_record_id id FROM pi_items WHERE last_attempt_status='failed'")
            count = self.query("SELECT COUNT(*) n FROM pi_items")[0]["n"]
            if self.name not in ("scan", "visual") and count != len(self.ids):
                raise ValueError("Missing ledger IDs")
            debt = self.query(
                "SELECT COUNT(DISTINCT record_id) n,MIN(created_at) oldest FROM pi_v4_inbox WHERE kind='debt'"
            )[0]
            if debt["n"] and self.name != "scan":
                debt["items"] = self.query(DEBT_QUERY)
            if self.name == "interrupt":
                leaves = [r for r in self.leaves() if not r["automatic"]]
                chain = self.store.get_job(leaves[0]["id"])["resumeCursor"]
                if chain["processed"] != len(self.ids) or not chain["eof"]:
                    raise ValueError("Resume chain did not account for every business position exactly once")
                log("recovered", cursor=chain, unique=count)
                ledger = score_a10(export_ledger_snapshot_from_sqlite(self.store.db_path, profile_id=self.pid))
                save(self.folder / "a10.json", ledger)
                if ledger["status"] != "pass":
                    raise ValueError("A10 failed after resume")
            if self.name == "cycle":
                save(self.folder / "watermarks.json", windows.watermarks(self.store, self.scopes[0]))
            log(
                "finish",
                total=count,
                failed=failed,
                manual=manual_review(self.store, self.pid),
                debt=debt,
                bundle=size(self.path),
                free=shutil.disk_usage(self.folder).free,
                **log.disk(self.store),
            )
        except Paused as exc:
            self.seal(bundle, True)
            log("pause", reason=str(exc), jobs=self.leaves(), **log.disk(self.store))
            raise
        except BaseException as exc:
            log("fatal", error=type(exc).__name__, message=str(exc), jobs=self.leaves(), **log.disk(self.store))
            raise
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
            self.store.close()
            bundle.close()
            log.file.close()
