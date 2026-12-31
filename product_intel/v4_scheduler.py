"""Managed V4 intake, bounded extraction and recovery for one Desktop service."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import AsyncExitStack
from dataclasses import replace
import logging
import sqlite3

from geefox_actuator.models.events import utc_now_iso
from . import v4_attempts as attempts, v4_jobs as jobs, v4_windows as windows
from .replay_errors import ReplayError
from .store import ProfileMaintenanceError
from .v4_checkpoint import confirmation, prepare_block
from .v4_dispatch import Resources, auto_scope, model_contract, scoped_profile, select_binding
from .v4_engine import finalize_and_persist_v4_chunk, prepare_fields, summarize_calls, v4_input

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.pool = Resources(service)
        self.tasks = {}
        self.orphans = set()
        self.wake = asyncio.Event()
        self.monitor = None
        self.day = utc_now_iso()[:10]
        self.closing = False
        self.pages = asyncio.Semaphore(4)
        self.scan_pages = asyncio.Semaphore(1)
        self.polling = asyncio.Lock()
        self.block_size = jobs.BLOCK
        self.conflicts = asyncio.Lock()

    @property
    def source(self):
        return self.service.desktop_store

    def context(self, pid, expected=None, *, trial=False, use_images=True):
        """Read profile, settings, field contract and release from the same WAL snapshot."""
        with self.store._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                self.store._check_profile_maintenance_conn(conn, pid)
                settings = self.store.settings_from_conn(conn, include_secrets=True)
                models = model_contract(settings)
                bindings = jobs.bindings_for(conn, pid)
                anchors = jobs.anchor_digest(conn, pid)
                profile, release = self.service.review_context(conn, pid, contract=(jobs.digest(bindings), anchors))
                if expected is not None:
                    use_images = expected["images"]
                config = jobs.extraction_config(profile, models=models, images=use_images, request=dict(
                    strict=True, routeTokens=220, textTokens=1536, temperature=0, thinking=False,
                    lexicon=profile.lexicon.manifest_sha256, pixels=profile.pixel_params,
                ))
                config.update(bindings=bindings, anchors=anchors)
                if expected is not None and config != expected:
                    raise jobs.Conflict("Extraction configuration changed")
                actual = jobs.release_state(conn, pid, config, prechecked=True)
                if actual != [release.release_id, release.release_digest]:
                    raise jobs.Conflict("Release snapshot mismatch")
                return profile, release, config, settings
            finally:
                conn.rollback()

    def receive(self, dataset, rule, ids, items, bindings):
        tickets = []
        for pid in sorted({b["profileId"] for b in bindings}):
            enabled = [b for b in bindings if b["profileId"] == pid]
            try:
                binding = select_binding(enabled, dataset, rule, automatic=True)
                if binding is None:
                    continue
                if len(ids) != len(items) or len(set(ids)) != len(ids):
                    raise ValueError("Misaligned persisted pairs")
                tickets.append(jobs.receive(self.store, auto_scope(binding, enabled), ids))
            except (ValueError, jobs.Conflict):
                for b in enabled:
                    windows.wake_scan(self.store, auto_scope(b, enabled))
                raise
            finally:
                self.notify()
        return tickets

    def notify(self):
        loop = self.service._loop
        if self.monitor:
            self.monitor.get_loop().call_soon_threadsafe(self.wake.set)
        elif loop and not loop.is_closed():
            loop.call_soon_threadsafe(self._schedule_poll)
        else:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return  # durable inbox, picked up on the next managed startup
            self._schedule_poll()

    def _schedule_poll(self):
        if not self.closing:
            self.service._track_bg_task(self.poll())

    def start(self):
        """Called only under Desktop's process-exclusive own_task_queue lock."""
        if self.monitor:
            return
        from .v4_review_release import recover_review_jobs
        recover_review_jobs(self.store)
        self.orphans.update(row["id"] for row in jobs.active_jobs(self.store)
                            if row["status"] == "running" and row["id"] not in self.tasks)
        self.recover()
        self.wake.set()
        self.monitor = asyncio.create_task(self._watch())

    def recover(self):
        for jid in list(self.orphans):
            try:
                run = jobs.read_run(self.store, jid)
                state = attempts.stop(self.store, run, "interrupted", orphan=True)
            except jobs.Conflict:
                state = self.store.get_job(jid)["status"]
            if state != "waitingMaintenance" and state != "running":
                self.orphans.discard(jid)

    async def _watch(self):
        while not self.closing:
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=30)
            except TimeoutError:
                pass
            self.wake.clear()
            try:
                observed = utc_now_iso()
                if observed[:10] != self.day:
                    await asyncio.to_thread(windows.close_day, self.store, observed)
                    self.day = observed[:10]
                await self.poll()
            except Exception:
                log.exception("V4 periodic recovery failed")

    async def close(self):
        self.closing = True
        self.wake.set()
        if self.monitor:
            await self.monitor
        await asyncio.gather(*set(self.tasks.values()), return_exceptions=True)
        await self.pool.close()

    def _track(self, ids, coro):
        task = asyncio.create_task(coro)
        for jid in ids:
            self.tasks[jid] = task

        def done(t):
            for jid in ids:
                self.tasks.pop(jid, None)
            if not t.cancelled() and t.exception():
                log.error("V4 execution stopped", exc_info=t.exception())
            else:
                self.wake.set()
        task.add_done_callback(done)
        return task

    def launch(self, jid, *, collect=False):
        if jid in self.tasks:
            return self.tasks[jid]
        return self._track([jid], self._chain(jid, collect))

    async def run(self, jid, wait):
        task = self.launch(jid)
        if wait:
            job, _ = await asyncio.shield(task)
            return job
        return self.store.get_job(jid)

    async def resume(self, job, wait):
        if not job.get("jobParams"):
            raise jobs.Conflict("Intake has not been admitted")
        _, _, config, settings = self.context(job["profileId"], job["jobParams"]["config"])
        if self.pool.outage and job["v4Kind"] != "scan":
            if self.pool.model and not self.pool.model.replay_bundle:
                self.pool.retired.append(self.pool.model)
                self.pool.model = None
            if not await self.pool.probe(self.pool.client(settings)):
                raise jobs.Conflict("Endpoint unavailable")
            self.pool.outage = None
        jid = jobs.resume(self.store, job["id"], config)
        self.wake.set()
        return await self.run(jid, wait)

    async def dataset(self, pid, dataset, rule, text_fields, image_fields, wait, *, use_images=True, **kwargs):
        _, _, config, _ = self.context(pid, use_images=use_images)
        bindings = config["bindings"]
        binding = select_binding(bindings, dataset, rule)
        if not rule and any(b["datasetName"] == dataset and b["ruleId"] for b in bindings):
            raise jobs.Conflict("Specify ruleId for a dataset with rule-specific bindings")
        scope = jobs.scope_for(pid, dataset, rule_id=rule, binding=binding)
        if binding and binding["autoTrigger"] and rule == binding["ruleId"]:
            scope = auto_scope(binding, bindings)
        if not binding or any(value and value != binding[key] for key, value in
                              (("textFields", text_fields), ("imageFields", image_fields))):
            if binding:
                raise jobs.Conflict("Requested fields differ from binding")
            scope.update(textFields=text_fields or [], imageFields=image_fields or [])
        jid = await asyncio.to_thread(windows.start_window, self.store, self.source, scope, config, **kwargs)
        return await self.run(jid, wait)

    async def explicit(self, pid, items, *, persist, bypass_cache=False, concurrency=16, use_images=True):
        if not 1 <= concurrency <= 64:
            raise ValueError("V4 concurrency must be between 1 and 64")
        profile, planning, config, settings = self.context(pid, trial=not persist, use_images=use_images)
        records = []
        for item in items:
            ds = item.get("sourceDataset") or ""
            raw = dict(id=item.get("recordId") or "", datasetName=ds, ruleId=item.get("ruleId"),
                       payload=item.get("item"), text=item.get("text") or "", images=item.get("images") or [])
            if item.get("expectedImageSha256ByIndex"):
                raw["expectedImageSha256ByIndex"] = item["expectedImageSha256ByIndex"]
            if item.get("cacheRefs"):
                raw["cacheRefs"] = item["cacheRefs"]
            selected = self._profile_for(profile, raw, config)
            if not raw["id"]:
                if not (raw["payload"] or raw["images"] or raw["text"].strip()):
                    raise ValueError("Missing stable input identity")
                binding = selected.bindings_by_dataset.get(ds, {})
                raw["contentHash"] = prepare_fields(selected, v4_input(raw, binding, use_images=use_images), binding, None)[-1]
            records.append(raw)
        if self.pool.model and self.pool.model.replay_bundle:
            ids = {r["id"] for r in records}
            if not all(ids) or len(ids) != len(records):
                raise ValueError("Recording and replay require unique non-empty record IDs")
        if persist:
            jid = jobs.freeze_manifest(self.store, jobs.scope_for(pid, ""), records, config,
                                       bypass_cache=bypass_cache, concurrency=concurrency)
            job, results = await asyncio.shield(self.launch(jid, collect=True))
        else:
            results = []
            client = self.pool.client(settings)
            sem = asyncio.Semaphore(concurrency)
            generation = self.pool.generation

            async def trial(raw):
                async with sem:
                    return await self.pool.extract(self._profile_for(profile, raw, config), raw, client,
                                                   generation=generation, planning_release=planning,
                                                   use_images=config["images"])

            for i in range(0, len(records), self.block_size):
                async with self.pool.blocks.take(True):
                    entries = await self._gather(trial(r) for r in records[i:i + self.block_size])
                    profile, release, _, _ = self.context(pid, config, trial=True)
                    batch, _ = finalize_and_persist_v4_chunk(
                        compiled=profile, m2_release=release, extracted_entries=entries)
                    results.extend(batch)
                    planning = release
            job = None
        response = dict(items=results, totalItems=len(records),
                        succeededItems=sum(r["status"] == "ok" for r in results),
                        failedItems=sum(r["status"] == "failed" for r in results))
        if profile.visual_contract:
            response["callStats"] = summarize_calls(results)
        if job:
            reason = "waitingMaintenance" if job.get("waitingMaintenance") else job["errorMessage"]
            response.update(jobId=job["id"], status=job["status"], resumeCursor=job["resumeCursor"],
                            reason=reason, pendingItems=len(records) - len(results))
        return response

    @staticmethod
    def _profile_for(profile, raw, config):
        binding = select_binding(config["bindings"], raw["datasetName"], raw.get("ruleId"))
        if not binding:
            if raw["datasetName"] in profile.bindings_by_dataset:
                raise jobs.Conflict("No matching rule binding")
            return profile
        return scoped_profile(profile, binding)

    @staticmethod
    async def _gather(coros):
        results = await asyncio.gather(*coros, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results

    def _check(self, generation):
        if self.closing or (generation is not None and (self.pool.outage or generation != self.pool.generation)):
            raise jobs.Conflict(self.pool.outage or "Interrupted")

    async def _chain(self, jid, collect):
        results = [] if collect else None
        while True:
            job = self.store.get_job(jid)
            if job["status"] != "queued":
                return job, results
            try:
                _, _, config, settings = self.context(job["profileId"], job["jobParams"]["config"])
                run = jobs.claim(self.store, jid, config)
            except ProfileMaintenanceError:
                return self.store.get_job(jid), results
            except (ValueError, jobs.Conflict, KeyError, OSError):
                jobs.pause_unclaimed(self.store, jid, "configuration_unavailable")
                return self.store.get_job(jid), results
            try:
                client = self.pool.client(settings)
                generation = self.pool.generation
                if run.params["kind"] == "scan":
                    generation = None
                await self._execute(run, client, generation, results)
            except ReplayError:
                self._stop(run, "replay_error", status="failed")
                raise
            except Exception as exc:
                reason = self.pool.outage or (str(exc) if isinstance(exc, jobs.Conflict) else type(exc).__name__)
                if not isinstance(exc, (jobs.Conflict, ProfileMaintenanceError)):
                    log.exception("V4 job %s stopped", jid)
                self._stop(run, reason)
            job = self.store.get_job(jid)
            if not job["nextJobId"]:
                return job, results
            jid = job["nextJobId"]

    def _stop(self, run, reason, **options):
        state = attempts.stop(self.store, run, reason, **options)
        if state in ("waitingMaintenance", "draining"):
            # This executor has drained, so recovery can safely own any residual receipt.
            self.orphans.add(run.job_id)
        return state

    async def _execute(self, run, client, generation, results):
        is_scan = run.params["kind"] == "scan"
        incremental = run.params["kind"] in ("manifest", "catchup")
        page_gate = self.scan_pages if is_scan else self.pages
        sem = asyncio.Semaphore(run.params.get("concurrency", 16))
        saved = {}
        preflight = True
        retries = 0
        while True:
            self._check(generation)
            try:
                async with page_gate:
                    page = await asyncio.to_thread(windows.read_page, self.store, self.source, run)
                    while True:
                        self._check(generation)
                        async with AsyncExitStack() as stack:
                            if not is_scan:
                                await stack.enter_async_context(self.pool.blocks.take(incremental))
                            if retries:
                                await stack.enter_async_context(self.conflicts)
                            profile, planning, _, _ = self.context(run.profile_id, run.params["config"])
                            cp = prepare_block(self.store, run, page[:self.block_size], source=self.source)
                            work = [(cp, page)]
                            # Reserve a second contiguous block only for unbounded, disjoint work.
                            if (not is_scan and len(page) > self.block_size and run.cursor["remaining"] is None
                                    and self.pool.blocks.active < 4 and not retries
                                    and run.params.get("failures", 0) < 224):
                                suffix = page[self.block_size:]
                                cursor = dict(run.cursor, block=run.block, after=cp.positions[-1].after)
                                second = prepare_block(self.store, replace(run, cursor=cursor),
                                                       suffix[:self.block_size], source=self.source)
                                if not {p.key for p in cp.positions}.intersection(p.key for p in second.positions):
                                    await stack.enter_async_context(self.pool.blocks.take(incremental))
                                    work.append((second, suffix))
                            if preflight and any(not p.reproject for b, _ in work for p in b.needed.values()):
                                if not await self.pool.probe(client):
                                    raise jobs.Conflict("Preflight failed")
                                preflight = False
                            await self._extract(work, profile, sem, client, generation, saved, planning)
                            self._check(generation)
                            for block, _ in work:
                                block = replace(block, run=run)
                                entries = [saved[(k, p.input_digest)] for k, p in block.needed.items()]
                                final, stats = await self._commit(block, entries)
                                if results is not None:
                                    results.extend(self._ordered(block, final, stats["outcomes"]))
                                for p in block.positions:
                                    saved.pop((p.key, p.input_digest), None)
                                run = replace(run, cursor=stats["cursor"])
                                retries = 0
                                page = page[len(block.positions):]
                                if run.cursor["eof"] or stats.get("nextJobId"):
                                    return
                            saved.clear()
                        if not page:
                            break
                        await asyncio.sleep(0)
            except (jobs.Conflict, OSError, sqlite3.OperationalError):
                self._check(generation)
                if retries >= 3 or self._stop(run, "retry_block", retry_block=True) != "running":
                    raise
                # A discarded failure no longer has a live ticket. Re-read the
                # committed streak before taking a redo slot for this key.
                saved = {k: v for k, v in saved.items() if v["result"]["status"] != "failed"}
                retries += 1
                await asyncio.sleep(.02 * retries)
                run = jobs.read_run(self.store, run.job_id)

    async def _extract(self, work, profile, sem, client, generation, saved, planning):
        async def one(cp, p, raw):
            key = (p.key, p.input_digest)
            if key in saved:
                return
            async with sem:
                self._check(generation)
                params = cp.run.params
                selected = (self._profile_for(profile, raw, params["config"])
                            if params["kind"] == "manifest" and not params["automatic"]
                            else scoped_profile(profile, params["scope"]))
                if p.reproject:
                    from .v4_review_release import restore_m1_entry
                    with self.store._borrow_readonly_conn() as conn:
                        row = conn.execute("""SELECT * FROM pi_items WHERE profile_id=? AND item_key=?
                            AND item_key IS NOT NULL AND item_key!='' AND v4_input_digest=?""",
                            (cp.run.profile_id, p.key, p.input_digest)).fetchone()
                    if not row:
                        raise jobs.Conflict("Lost extraction evidence")
                    entry = restore_m1_entry(row, compiled=selected)
                    entry["inputDigest"] = p.input_digest
                    saved[key] = entry
                else:
                    saved[key] = await self.pool.extract(
                        selected, raw, client, run=cp.run, pos=p, generation=generation,
                        planning_release=planning, use_images=params["config"]["images"],
                    )

        calls = []
        for cp, page in work:
            by_key = {p.key: raw for p, raw in zip(cp.positions, page)}
            calls.extend(one(cp, p, by_key[key]) for key, p in cp.needed.items())
        await self._gather(calls)

    async def _commit(self, cp, entries):
        for retry in range(4):
            try:
                profile, release, _, _ = self.context(cp.run.profile_id, cp.run.params["config"])
                return await asyncio.to_thread(
                    finalize_and_persist_v4_chunk, compiled=profile, m2_release=release, store=self.store,
                    extracted_entries=entries, checkpoint=cp, persist_result=True)
            except ProfileMaintenanceError:
                if self.closing:
                    raise
                while True:
                    state = self.store.get_profile_maintenance_state(cp.run.profile_id)
                    if not state["maintenanceJobId"]:
                        break
                    if self.closing or (state.get("maintenanceJob") or {}).get("status") == "failed":
                        raise
                    await asyncio.sleep(.1)
            except sqlite3.Error:
                with self.store._borrow_readonly_conn() as conn:
                    receipt = confirmation(conn, cp)
                if receipt:
                    return [], receipt
                if retry == 3:
                    raise
                await asyncio.sleep(.05 * (retry + 1))
        raise jobs.Conflict("Unstable release")

    def _ordered(self, cp, final, outcomes):
        committed = dict(zip(cp.needed, final))
        with self.store._borrow_readonly_conn() as conn:
            keys = [p.key for p in cp.positions]
            rows = conn.execute(f"""SELECT * FROM pi_items WHERE profile_id=? AND item_key IS NOT NULL
                AND item_key!='' AND item_key IN ({','.join('?' for _ in keys)})""", [cp.run.profile_id, *keys])
            items = {r["item_key"]: r for r in rows}
        emitted = set()
        for pos, status in zip(cp.positions, outcomes):
            row = items.get(pos.key)
            result = committed.get(pos.key)
            if result is None and status in ("failed", "manual"):
                result = dict(recordId=pos.rid, status="failed", category="FAILED", attributes={}, groups={},
                              errorMessage=row["last_attempt_error"])
            if result is None:
                result = dict(self.store._row_to_item(row), recordId=pos.rid, status="ok",
                              category=row["routed_category"], calls={})
            if pos.key in emitted:
                result = dict(result, calls={})
            emitted.add(pos.key)
            yield dict(result, profileId=cp.run.profile_id, profileVersion=cp.run.params["config"]["profileVersion"],
                       itemId=row["id"] if row else None, cacheHit=status == "cached")

    async def poll(self, *, force=False):
        """Reconcile old runners before admitting inbox, fast windows and due scans."""
        async with self.polling:
            await self._poll(force)

    async def _poll(self, force):
        self.recover()
        if self.closing:
            return
        pending_jobs = jobs.active_jobs(self.store)
        if self.pool.outage and any(r["status"] == "queued" and r["v4_kind"] != "scan" for r in pending_jobs):
            try:
                settings = self.store.get_settings(include_secrets=True)
                if await self.pool.probe(self.pool.client(settings)):
                    self.pool.outage = None
            except Exception:
                pass
        for row in pending_jobs:
            if len(self.tasks) >= 8:
                break
            if self.pool.outage and row["v4_kind"] != "scan":
                continue
            if row["status"] == "queued" and row["id"] not in self.tasks:
                if not self.store.get_profile_maintenance_state(row["profile_id"])["maintenanceJobId"]:
                    self.launch(row["id"])
        if not self.source or self.store.get_settings()["engineMode"] != "v4":
            return
        groups = defaultdict(list)
        for binding in self.store.list_bindings():
            if binding["enabled"] and binding["autoTrigger"]:
                groups[binding["profileId"]].append(binding)
        for pid, bindings in groups.items():
            try:
                await self._poll_profile(pid, bindings, force)
            except ProfileMaintenanceError:
                continue
            except (ValueError, jobs.Conflict):
                log.exception("V4 intake blocked for %s", pid)

    async def _poll_profile(self, pid, bindings, force):
        _, _, config, _ = self.context(pid)
        admitted = []
        capacity = 0 if self.pool.outage else min(4, 8 - len(self.tasks))
        for _ in range(capacity):
            jid = jobs.admit_next(self.store, pid, config)
            if not jid:
                break
            admitted.append(self.launch(jid))
        if admitted and not self.monitor:
            await asyncio.gather(*admitted)
        due = []
        for b in bindings:
            if select_binding(bindings, b["datasetName"], b["ruleId"]) != b:
                raise jobs.Conflict("Ambiguous automatic binding")
            scope = auto_scope(b, bindings)
            if not self.pool.outage:
                jid = await asyncio.to_thread(windows.start_window, self.store, self.source, scope, config,
                                              kind="catchup")
                if jid:
                    self.launch(jid)
            with self.store._borrow_readonly_conn() as conn:
                row = windows._stream(conn, jobs.digest(scope))
            if not row or (not row["scan_owner_id"] and (
                    force or row["wake_at"] or (row["next_due_at"] or "") <= utc_now_iso())):
                due.append(scope)
        if not due:
            return
        datasets = tuple(sorted({scope["datasetName"] for scope in due}))
        start = utc_now_iso()
        upper = await asyncio.to_thread(self.source.emitted_window, dataset_name=datasets, by_id=True)
        ids = []
        for scope in due:
            jid = windows.start_window(self.store, self.source, scope, config, kind="scan",
                                       force=force, scan_bound=(start, upper))
            if jid:
                ids.append(jid)
        if ids:
            self._track(ids, self._scan(ids, datasets, config))

    async def _scan(self, ids, datasets, config):
        """One PRIMARY walk. Each stream commits its own positions and handoffs.

        A mid-page crash leaves independent I values. The ordinary resume path
        reads only that binding's remaining suffix, bounded by the original J.
        """
        active = {}
        try:
            for jid in ids:
                active[jid] = jobs.claim(self.store, jid, config)
            high = active[ids[0]].params["high"]
            after = None
            while active and not self.closing:
                async with self.scan_pages:
                    page = await asyncio.to_thread(self.source.scan_emitted_ids, dataset_name=datasets,
                                                   rule_id=None, after=after, high=high)
                    through = page[-1]["id"] if page else None
                    handed_off = False
                    for jid, run in list(active.items()):
                        records = [r for r in page if windows.belongs(run.params["scope"], r)]
                        while True:
                            for retry in range(4):
                                cp = prepare_block(self.store, run, records, source=self.source)
                                if len(records) == len(cp.positions):
                                    cp = replace(cp, scan_through=through)
                                try:
                                    _, stats = await self._commit(cp, [])
                                    break
                                except jobs.Conflict:
                                    # Catch-up may have just satisfied one of the differences.
                                    if retry == 3:
                                        raise
                                    await asyncio.sleep(.02 * (retry + 1))
                            handed_off |= stats["cursor"]["handoffs"] > run.cursor["handoffs"]
                            records = records[len(cp.positions):]
                            run = replace(run, cursor=stats["cursor"])
                            if run.cursor["eof"]:
                                del active[jid]
                                break
                            active[jid] = run
                            if not records:
                                break
                            await asyncio.sleep(0)
                    after = through
                    if self.monitor and handed_off:
                        self.wake.set()
        finally:
            for run in active.values():
                self._stop(run, "scan_interrupted")

    async def drain(self):
        while self.tasks:
            await asyncio.shield(asyncio.gather(*set(self.tasks.values())))
            await asyncio.sleep(0)
            await self.poll()
