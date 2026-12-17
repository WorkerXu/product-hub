"""M3 live entries and recovery, using only fictional data and in-process transports."""
import asyncio
from contextlib import closing
import json
import subprocess
import sys
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from backend.product_intel_routes import create_product_intel_router
from backend.server import _make_emit_context
from backend.store import DesktopStore
from product_intel import v4_jobs as jobs, v4_windows as windows
from product_intel import v4_attempts, v4_engine, v4_review_release as rr
from product_intel.store import ProductIntelStore
from product_intel.v4_checkpoint import Checkpoint
from product_intel.mock_model import MockModelTransport
from product_intel.service import ProductIntelService
from product_intel.v4_dispatch import auto_scope
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B
from test_product_intel_v4_m2_phase_a import _assert_a10_pass
from test_product_intel_v4_m2_phase_c import _preview_args, _setup_synth_env
from test_product_intel_v4_m3 import DS, TS, barrier, change, kill_at, populate, spawn


class Endpoint(MockModelTransport):
    healthy = True
    delay = False

    async def handle_async_request(self, request):
        if request.method == "GET" and request.url.path.endswith("/models"):
            model = DEFAULT_MODEL_9B if request.url.host == "primary" else DEFAULT_MODEL_4B
            return httpx.Response(200, json={"data": [{"id": model if self.healthy else "wrong"}]})
        if self.delay:
            await asyncio.sleep(.003)
        return await super().handle_async_request(request)


def snapshot(path, version):
    return dict(releaseId=version, lexiconDir=str(path / "synth_lex"),
                approvedRules=[dict(ruleId=version + "-redirect", attrCode="series", surface="旧别名",
                                    brandScope="brand_alpha", ruleKind="nickname",
                                    targetConceptId="series_alpha_" + ("orbit" if version == "base" else "star"))])


def setup(path, *, both=False, transport=None):
    store, profile, compiled, _ = _setup_synth_env(path)
    pid = profile["id"]
    release = compile_m2_release(snapshot(path, "base"), profile=compiled)
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version, items=[],
                    m2_release=release, seed_declared_groups=True)
    store.update_settings(dict(engineMode="v4",
                               defaultModel=dict(baseUrl="http://primary/v1", model=DEFAULT_MODEL_9B),
                               advancedModel=dict(enabled=True, enableThinking=False,
                                                  baseUrl="http://secondary/v1", model=DEFAULT_MODEL_4B)))
    for binding in store.list_bindings():
        store.update_binding(binding["id"], dict(autoTrigger=both or binding["datasetName"] == DS))
    store.close()
    return reopen(path, transport), pid


def reopen(path, transport=None):
    return ProductIntelService(path / "pi_store", desktop_store=DesktopStore(path / "source"),
                               transport=transport or Endpoint())


def item(i):
    return dict(title=f"星辉 旧别名 手提包 {i}", category_name="箱包", brand_name="星辉")


def entry(i):
    return dict(item=item(i), sourceDataset=DS, recordId=f"i{i:04}", ruleId="rule")


def query(store, sql, args=()):
    with store._borrow_readonly_conn() as db:
        return [dict(r) for r in db.execute(sql, args)]


@pytest.mark.asyncio
async def test_live_callback_and_rest(tmp_path):
    svc, pid = setup(tmp_path)
    store = svc.store
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    api = "/desktop/product-intel"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.headers["X-Product-Hub-CSRF"] = (await client.get(api + "/csrf-token")).json()["csrfToken"]

        async def post(path, **kwargs):
            response = await client.post(api + path, json=dict(profileId=pid, **kwargs))
            assert response.status_code == 200, response.text
            return response.json()

        dry = await post("/run-single", engine="v4", item=item(1), sourceDataset=DS, persistResult=False)
        assert dry["status"] == "ok"
        for table in ("pi_items", "pi_jobs", "pi_v4_inbox", "pi_v4_streams"):
            assert not query(store, "SELECT 1 FROM " + table)
        single = await post("/run-single", item=item(1), sourceDataset=DS)
        assert single["itemId"] and not single["cacheHit"]
        again = await post("/run-single", item=item(1), sourceDataset=DS)
        assert again["cacheHit"] and single["itemId"] == again["itemId"]
        batch = await post("/run-batch", items=[entry(1), entry(2), entry(1)], concurrency=2)
        assert [r["recordId"] for r in batch["items"]] == ["i0001", "i0002", "i0001"], batch
        assert batch["succeededItems"] == 3
        bad = await client.post(api + "/run-batch", json=dict(profileId=pid, items=[entry(1)], useSecondary=False))
        assert bad.status_code == 422
        ctx = _make_emit_context(svc.desktop_store, run_id="r", rule_id="rule", rule_name="n", pi_service=svc)
        emitted = ctx.persist_records(run_id="r", rule_id="rule", rule_name="n", node_id="n", dataset_name=DS,
                                      items=[item(3), item(4), item(5)], business_keys=["x", "x", "y"])
        await svc.wait_background_jobs()
        ids = [rid for rid, _ in emitted["persistedPairs"]]
        assert len(ids) == 2
        assert {r["source_record_id"] for r in query(store, "SELECT source_record_id FROM pi_items")} >= set(ids)
        job = (await post("/jobs/run-dataset", datasetName=DS, waitForCompletion=True, limit=0))["job"]
        assert job["v4Kind"] == "backfill" and job["cacheHitCount"] == 2, job
        assert job["resumeCursor"]["eof"]
        assert not query(store, "SELECT 1 FROM pi_v4_inbox WHERE kind='debt'")
        _assert_a10_pass(store.db_path, pid)
    await svc.close()


def preview(store, pid, rollback):
    change = (dict(target_release_id="base") if rollback else
              dict(release_snapshot=snapshot(store.data_dir.parent, "next")))
    return dict(**_preview_args(store, pid, **change), **change)


def switch(store, pid, rollback=False, approved=None):
    fn = rr.rollback_review_release if rollback else rr.publish_review_release
    return fn(store, profile_id=pid, operator="test", **(approved or preview(store, pid, rollback)))


def seq(store):
    return query(store, "SELECT change_seq FROM pi_profile_state_seq")[0]["change_seq"]


def publish_child(path, pipe, pid, rollback, stage):
    store = ProductIntelStore(path)
    approved = preview(store, pid, rollback)
    verify = rr.verify_release_equivalence_against_full_rebuild

    def hold(*args, **kwargs):
        if stage == "verify":
            barrier(pipe, stage)
        result = verify(*args, **kwargs)
        assert result["equivalent"]
        if stage == "switch":
            barrier(pipe, stage)
        return result

    if stage == "preview":
        barrier(pipe, stage)
    with patch.object(rr, "verify_release_equivalence_against_full_rebuild", hold):
        switch(store, pid, rollback, approved)
    pipe.send("ok")


async def drain(svc):
    await svc.v4.poll()
    await svc.v4.drain()
    await svc.close()


@pytest.mark.parametrize("stage", ["preview", "verify", "switch"])
@pytest.mark.parametrize("action", ["receive", "restart", "both"])
@pytest.mark.parametrize("rollback", [False, True])
def test_maintenance_races(tmp_path, stage, action, rollback):
    svc, pid = setup(tmp_path)
    store = svc.store
    populate(svc.desktop_store, 1)
    if rollback:
        switch(store, pid)
    proc, pipe = spawn(publish_child, store, pid, rollback, stage)
    assert pipe.poll(30) and pipe.recv() == stage
    ticket = None
    if action != "restart":
        before = seq(store)
        ticket, = svc.on_records_persisted(dataset_name=DS, rule_id="rule", record_ids=["i0000"], items=[{}])
        assert before == seq(store)
        assert bool(store.get_job(ticket).get("waitingMaintenance")) == (stage != "preview")
    if action == "receive":
        pipe.send("go")
        assert pipe.poll(30) and pipe.recv() == "ok"
        proc.join(15)
        assert proc.exitcode == 0
    else:
        proc.kill()
        proc.join(15)
        assert proc.exitcode == -9
        svc = reopen(tmp_path)
        store = svc.store
        rr.recover_review_jobs(store)
        state = store.get_profile_maintenance_state(pid)
        assert state["activeReleaseId"] == ("next" if rollback else "base")
        if stage != "preview":
            assert state["maintenanceJobId"] and state["maintenanceJob"]["status"] == "failed"
            assert not jobs.active_jobs(store)
        switch(store, pid, rollback)
    assert not store.get_profile_maintenance_state(pid)["maintenanceJobId"]
    asyncio.run(drain(svc))
    if ticket:
        assert store.get_job(ticket)["status"] == "completed"
    assert not query(store, "SELECT 1 FROM pi_v4_inbox WHERE kind IN ('debt','queued')")
    assert len(query(store, "SELECT 1 FROM pi_items")) == 1
    _assert_a10_pass(store.db_path, pid)


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("stage", ["extract", "grouped", "commit"])
async def test_late_projection_and_stale_preview(tmp_path, monkeypatch, rollback, stage):
    svc, pid = setup(tmp_path)
    store = svc.store
    if rollback:
        switch(store, pid)
    old = preview(store, pid, rollback)
    initial = await svc.process_batch(profile_id=pid, items=[entry(0)])
    assert initial["succeededItems"] == 1
    with pytest.raises(rr.ReviewConflictError, match="preview_stale"):
        switch(store, pid, rollback, old)

    switched = False

    def flip():
        nonlocal switched
        if not switched:
            switched = True
            switch(store, pid, rollback)

    if stage == "extract":
        original = svc._transport.handle_async_request

        async def delayed(request):
            if request.method == "POST":
                flip()
            return await original(request)
        monkeypatch.setattr(svc._transport, "handle_async_request", delayed)
    elif stage == "grouped":
        commit = v4_engine.commit_v4_chunk

        def before(*args, **kwargs):
            flip()
            return commit(*args, **kwargs)
        monkeypatch.setattr(v4_engine, "commit_v4_chunk", before)
    else:
        recheck = Checkpoint.recheck

        def race(self):
            checked = recheck(self)
            flip()
            return checked
        monkeypatch.setattr(Checkpoint, "recheck", race)

    calls = svc._transport.call_count
    result = await svc.process_batch(profile_id=pid, items=[entry(1)])
    assert switched and result["succeededItems"] == 1, result
    assert svc._transport.call_count == calls + 1
    expected = "series_alpha_" + ("orbit" if rollback else "star")
    assert result["items"][0]["groups"]["series"]["targetConceptId"] == expected
    compiled, release, _, _ = svc.v4.context(pid)
    assert result["resumeCursor"]["release"] == [release.release_id, release.release_digest]
    assert rr.verify_release_equivalence_against_full_rebuild(
        store, compiled=compiled, target_release=release)["equivalent"]
    _assert_a10_pass(store.db_path, pid)
    await svc.close()


def request_child(path, pipe, pid, point):
    async def run():
        svc = reopen(path.parent)
        original = svc._transport.handle_async_request
        finish = v4_attempts.finish

        async def http(request):
            if request.method == "GET":
                return await original(request)
            pipe.send("sent")
            response = pipe.recv()
            if response == 503:
                return httpx.Response(503, text="colab stopped")
            return await original(request)

        def reported(store, *args, **kwargs):
            if point == "received":
                barrier(pipe, point)
            if point == "result":
                store.get_v4_writer_conn().set_trace_callback(
                    lambda sql: barrier(pipe, point) if sql == "COMMIT" else None)
            result = finish(store, *args, **kwargs)
            barrier(pipe, "persisted")
            return result

        svc._transport.handle_async_request = http
        with patch.object(v4_attempts, "finish", reported):
            await svc.process_batch(profile_id=pid, items=[entry(1)])
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("response", [200, 503])
@pytest.mark.parametrize("point", ["received", "result", "persisted"])
async def test_locked_sigkill(tmp_path, rollback, response, point):
    svc, pid = setup(tmp_path)
    store = svc.store
    if rollback:
        switch(store, pid)
    proc, pipe = spawn(request_child, store, pid, point)
    assert pipe.poll(30) and pipe.recv() == "sent"
    jid = jobs.active_jobs(store)[0]["id"]
    old = store.get_job(jid)
    publisher, hold = spawn(publish_child, store, pid, rollback, "verify")
    assert hold.poll(30) and hold.recv() == "verify"
    before = seq(store)
    pipe.send(response)
    kill_at(proc, pipe, point)
    assert seq(store) == before
    publisher.kill()
    publisher.join(15)
    assert publisher.exitcode == -9
    svc = reopen(tmp_path)
    store = svc.store
    svc.v4.start()
    before = seq(store)
    svc.v4.recover()
    assert store.get_job(jid) == dict(old, waitingMaintenance=True)
    assert not query(store, "SELECT 1 FROM pi_items")
    with store._borrow_readonly_conn() as db:
        ticket, = v4_attempts.tickets(db, jid).values()
    call, = ticket["calls"].values()
    status = ("failed" if response == 503 else "ok") if point == "persisted" else "unknown"
    assert call["status"] == status and seq(store) == before
    switch(store, pid, rollback)
    svc.v4.recover()
    paused = store.get_job(jid)
    assert paused["status"] == "paused" and paused["processed"] == 0
    attempts = paused["jobParams"]["attempts"]
    ref, = attempts
    assert attempts[ref]["status"] == status
    done = await svc.resume_job(jid, wait_for_completion=True)
    assert done["processed"] == done["succeeded"] == 1, done
    retry, = done["jobParams"]["attempts"].values()
    assert retry["redoOf"] == ref and retry["status"] == "ok" and retry["committed"]
    assert store.get_job(jid)["jobParams"]["attempts"] == attempts
    assert query(store, "PRAGMA integrity_check")[0]["integrity_check"] == "ok"
    _assert_a10_pass(store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_a11_original_manifest(tmp_path):
    from product_intel.v4_fault_injection import (
        FaultInjectingImageTransport, FaultInjectingTransport, V4FaultController, build_a11_fault_plan,
        get_active_fault_record_id,
    )
    from tools.attr_eval.schema import load_fault_manifest, load_predictions_jsonl
    from tools.attr_eval.score import score_a11

    svc, pid = setup(tmp_path)
    compiled = svc.v4.context(pid)[0]
    candidates = [entry(i) for i in range(12)] + [
        dict(recordId=f"route{i}", sourceDataset=DS, item=dict(title=f"X{i}"),
             images=["https://image.invalid/test.jpg"]) for i in range(12)]
    plan = build_a11_fault_plan(compiled, candidates, count_per_type=3, seed=20261214)
    manifest = plan.write_manifest(tmp_path / "faults.json")
    controller = V4FaultController(plan)
    svc.v4.pool.fault_controller = controller
    healthy = Endpoint()
    model = FaultInjectingTransport(healthy, controller)
    images = FaultInjectingImageTransport(None, controller)

    async def dispatch(request):
        if request.url.host == "image.invalid":
            return await images.handle_async_request(request)
        if controller.was_fired(get_active_fault_record_id()):
            return await healthy.handle_async_request(request)
        return await model.handle_async_request(request)

    svc._transport = httpx.MockTransport(dispatch)
    predictions = tmp_path / "failed.jsonl"
    by_id = {r["recordId"]: r for r in candidates}
    with predictions.open("w") as output:
        for fault in plan.entries:
            result = await svc.process_batch(profile_id=pid, items=[by_id[fault.record_id]])
            job = svc.store.get_job(result["jobId"])
            archive = job["jobParams"]["attempts"]
            failed, = [c for c in archive.values() if c["status"] == "failed"]
            assert controller.was_fired(fault.record_id) and failed["step"] == fault.target_stage
            prediction = v4_attempts.failure_prediction(failed, attribute=fault.attr_code)
            assert prediction["record_id"] == fault.record_id and not prediction["groups"]
            print(json.dumps(prediction), file=output)
            if fault.fault_type == "http_5xx":
                assert job["status"] == "paused" and job["processed"] == 0 and failed["httpStatus"] == 503
                done = await svc.resume_job(job["id"], wait_for_completion=True)
                assert done["succeeded"] == 1 and svc.store.get_job(job["id"])["jobParams"]["attempts"] == archive
            else:
                assert job["failed"] == 1, (fault, job["errorMessage"])
    report = score_a11(load_fault_manifest(manifest), load_predictions_jsonl(predictions))
    print(json.dumps(report))
    assert report["passed"] and report["total_injected"] == 18
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_preflight_limit_cancel_and_late_503(tmp_path):
    svc, pid = setup(tmp_path)
    populate(svc.desktop_store, 513)
    svc._transport.healthy = False
    job = await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, wait_for_completion=True,
                                        record_filter=[dict(op="eq", field="keep", values=[1])], limit=37)
    assert job["status"] == "paused" and job["processed"] == job["failed"] == 0
    svc._transport.healthy = True
    svc._transport._fault_injector = lambda body, n: httpx.Response(503) if n == 31 else None
    failed = await svc.resume_job(job["id"], wait_for_completion=True)
    assert failed["status"] == "paused" and failed["resumeCursor"]["remaining"] == 7, failed
    assert failed["processed"] == 30 and failed["resumeCursor"]["after"][-1] == "i0031"
    svc.store.update_settings(dict(advancedModel=dict(baseUrl="http://replacement/v1")))
    done = await svc.resume_job(failed["id"], wait_for_completion=True)
    assert done["processed"] == 7 and done["resumeCursor"]["succeeded"] == 37
    svc._transport.delay = True
    pending = await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, limit=0, bypass_cache=True)
    await asyncio.sleep(.02)
    svc.cancel_job(pending["id"])
    await svc.v4.tasks[pending["id"]]
    assert svc.store.get_job(pending["id"])["status"] == "cancelled"
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_whitespace_redo_is_durable_and_local_to_previous_failure(tmp_path):
    endpoint = Endpoint()
    svc, pid = setup(tmp_path, transport=endpoint)
    send = endpoint.handle_async_request
    requests = {i: [] for i in range(4)}

    async def truncate(request):
        if request.method != "POST":
            return await send(request)
        body = json.loads(request.content)
        assert request.url.host == "primary"
        i = next(n for n in requests if item(n)["title"] in body["messages"][-1]["content"])
        requests[i].append(body)
        if len(requests[i]) == 3 and i != 0:
            return await send(request)
        reason, content = ("length", '{"key":' + "\n" * 21000 + "   " + "\n" * 21000)
        if i == 1 or (i == 3 and len(requests[i]) == 2):
            content = " " * 127
        if i == 2:
            reason, content = "stop", " " * 256
        return httpx.Response(200, json={"choices": [{"finish_reason": reason, "message": {"content": content}}]})

    endpoint.handle_async_request = truncate
    for round_number in range(3):
        result = await svc.process_batch(profile_id=pid, items=[entry(i) for i in requests], concurrency=4)
        assert result["failedItems"] == (4 if round_number < 2 else 1)
        calls = svc.store.get_job(result["jobId"])["jobParams"]["attempts"]
        assert len([c for c in calls.values() if c["status"] == "failed"]) == result["failedItems"]
        if round_number == 0:
            assert {c["recordId"]: c.get("whitespaceRun") for c in calls.values()} == {
                "i0000": 42003, "i0001": None, "i0002": None, "i0003": 42003,
            }
            await svc.close()
            svc.store.close()
            svc = reopen(tmp_path, endpoint)
    assert [m["recordId"] for m in v4_attempts.manual_review(svc.store, pid)] == ["i0000"]
    for i, bodies in requests.items():
        assert [b.pop("frequency_penalty", None) for b in bodies] == {
            0: [None, .25, .5], 1: [None] * 3, 2: [None] * 3, 3: [None, .25, None],
        }[i]
        assert bodies[0] == bodies[1] == bodies[2]
        assert bodies[0]["max_completion_tokens"] == 1536
        assert bodies[0]["response_format"]["json_schema"]["strict"]
    await svc.close()
    svc.store.close()


@pytest.mark.asyncio
async def test_concurrent_whitespace_failures_recheck_committed_streak(tmp_path):
    svc, pid = setup(tmp_path)
    endpoint = svc._transport
    send = endpoint.handle_async_request
    barrier = asyncio.Barrier(2)
    penalties = []

    async def simultaneous(request):
        if request.method == "POST":
            penalties.append(json.loads(request.content).get("frequency_penalty"))
            if len(penalties) <= 2:
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return httpx.Response(200, json={"choices": [
                    {"finish_reason": "length", "message": {"content": "\n" * 40000}},
                ]})
        return await send(request)

    endpoint.handle_async_request = simultaneous
    results = await asyncio.gather(*(svc.process_batch(profile_id=pid, items=[entry(0)]) for _ in range(2)))
    assert penalties == [None, None, .25]
    assert sum(r["succeededItems"] for r in results) == 1
    calls = [c for r in results for c in svc.store.get_job(r["jobId"])["jobParams"]["attempts"].values()]
    assert sorted(c["committed"] for c in calls if c["status"] == "failed") == [False, True]
    assert not query(svc.store, "SELECT 1 FROM pi_v4_inbox WHERE kind IN ('manual','retry_state')")
    await svc.close()
    svc.store.close()


@pytest.mark.asyncio
async def test_scan_redos_link_receipts_and_cache_ref_edit_releases_manual(tmp_path):
    svc, pid = setup(tmp_path)
    store, source = svc.store, svc.desktop_store
    populate(source, 1)
    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET payload_json=?,cache_refs_json=?",
                   (json.dumps(item(0)), '[{"key":"old"}]'))
    binding, = store.list_bindings(profile_id=pid, dataset_name=DS)
    scope = auto_scope(binding, [binding])
    endpoint = svc._transport
    send = endpoint.handle_async_request
    calls = []

    async def truncate(request):
        if request.method == "POST":
            calls.append(json.loads(request.content).get("frequency_penalty"))
            if len(calls) <= 3:
                return httpx.Response(200, json={"choices": [
                    {"finish_reason": "length", "message": {"content": "\n" * 4096}},
                ]})
        return await send(request)

    endpoint.handle_async_request = truncate
    job = await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, baseline=True, limit=0,
                                        wait_for_completion=True)
    assert job["failed"] == 1
    for expected in (2, 3, 3, 3):
        await svc.v4.poll(force=True)
        await svc.v4.drain()
        assert len(calls) == expected
    manual, = v4_attempts.manual_review(store, pid)
    assert manual["failureCount"] == 3 and windows.watermarks(store, scope)["manual"] == [manual]
    previous = None
    for row in query(store, "SELECT job_params_json FROM pi_jobs WHERE failed>0 ORDER BY created_at"):
        (ref, call), = json.loads(row["job_params_json"])["attempts"].items()
        assert call["status"] == "failed" and call.get("redoOf") == previous
        previous = ref
    assert previous in manual["references"].values()
    assert not query(store, "SELECT 1 FROM pi_v4_inbox WHERE kind IN ('queued','execution')")

    with closing(source._connect()) as db, db:
        db.execute("UPDATE emitted_records SET cache_refs_json=?", ('[{"key":"new"}]',))
    await svc.v4.poll(force=True)
    await svc.v4.drain()
    assert not v4_attempts.manual_review(store, pid)
    assert calls == [None, .25, .5, None]
    assert not windows.watermarks(store, scope)["debts"]
    assert query(store, "SELECT status,v4_row_version FROM pi_items") == [
        dict(status="completed", v4_row_version=4)]
    single = await svc.process_single(profile_id=pid, item=item(0), source_dataset=DS, source_record_id="i0000",
                                      rule_id="rule", cache_refs=[dict(key="new")])
    assert single["cacheHit"]
    _assert_a10_pass(store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_shared_scan_missed_day_end(tmp_path, monkeypatch):
    from datetime import datetime
    from time import monotonic

    svc, pid = setup(tmp_path, both=True)
    store, source = svc.store, svc.desktop_store
    populate(source, 513)
    with closing(source._connect()) as db, db:
        db.executemany("UPDATE emitted_records SET payload_json=? WHERE id=?",
                       [(json.dumps(item(i)), f"i{i:04}") for i in range(513)])
        db.execute("UPDATE emitted_records SET dataset_name='ds_synth_b' WHERE id='i0512'")
    bindings = store.list_bindings()
    binding = next(b for b in bindings if b["datasetName"] == DS)
    scope = auto_scope(binding, bindings)
    for b in bindings:
        job = await svc.start_dataset_batch(profile_id=pid, dataset_name=b["datasetName"],
                                            limit=0, baseline=True, wait_for_completion=True)
        assert job["status"] == "completed"
    assert windows.watermarks(store, scope)["after"][-1] == "i0511"
    pages = []
    read = source.scan_emitted_ids
    commits = []

    def after_first_page(**kwargs):
        assert kwargs["dataset_name"] == (DS, "ds_synth_b")
        if kwargs["after"] == "i0255" and not commits:
            assert windows.watermarks(store, scope)["scan"]["after"] == "i0255"
            change(source, "i0002", "B", "2000")
            change(source, "i0004", "same K")
            with closing(source._connect()) as db, db:
                for rid in ("a0000", "z9999"):
                    db.execute("""INSERT INTO emitted_records
                        (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
                        VALUES(?,'run','rule','name','node',?,0,'{}','[]','2000')""", (rid, DS))
            commits.append(monotonic())
        page = read(**kwargs)
        pages.append(len(page))
        return page

    monkeypatch.setattr(source, "scan_emitted_ids", after_first_page)
    await svc.v4.poll()
    await svc.v4.drain()
    assert pages == [256, 256, 1]
    close_time = jobs.utc_now_iso()
    day = windows.freeze_watermarks(store, scope, close_time)
    assert day["unknown"] == [day["scanned"]["start"], close_time]
    assert day["scanned"]["differences"] == 0 and day["processed"] == day["scanned"]
    assert day["scanned"]["high"] == "i0512"
    assert day["scanned"]["scanned"] == 512
    await svc.v4.poll(force=True)
    await asyncio.gather(*set(svc.v4.tasks.values()))
    pending = windows.watermarks(store, scope)
    assert pages == [256, 256, 1, 256, 256, 3]
    assert pending["scanned"]["differences"] == 4
    assert {d["record_id"] for d in pending["debts"]} == {"a0000", "i0002", "i0004", "z9999"}
    assert pending["processed"] == day["processed"]
    await svc.v4.poll()
    await svc.v4.drain()
    final = windows.watermarks(store, scope)
    assert not final["debts"] and final["processed"] == final["scanned"]
    assert windows.freeze_watermarks(store, scope, close_time) == day
    assert len(query(store, "SELECT 1 FROM pi_items")) == 515
    time_of = datetime.fromisoformat
    print("controlled scan", pages, "commit to settle", monotonic() - commits[0],
          "P", time_of(final["scanned"]["start"]) - time_of(day["scanned"]["start"]),
          "F", [time_of(s["end"]) - time_of(s["start"]) for s in [day["scanned"], final["scanned"]]],
          "T after EOF", time_of(final["processed"]["settledAt"]) - time_of(final["scanned"]["end"]))
    _assert_a10_pass(store.db_path, pid)
    compiled, release, _, _ = svc.v4.context(pid)
    assert rr.verify_release_equivalence_against_full_rebuild(
        store, compiled=compiled, target_release=release)["equivalent"]
    await svc.close()


@pytest.mark.parametrize("rollback", [False, True])
def test_failed_verification_cli_and_lost_wake(tmp_path, rollback):
    svc, pid = setup(tmp_path)
    store = svc.store
    if rollback:
        switch(store, pid)
    populate(svc.desktop_store, 1)
    with patch.object(rr, "verify_release_equivalence_against_full_rebuild", return_value={"equivalent": False}):
        with pytest.raises(rr.ReviewEquivalenceError):
            switch(store, pid, rollback)
    state = store.get_profile_maintenance_state(pid)
    assert state["activeReleaseId"] == ("next" if rollback else "base") and state["maintenanceJobId"]
    ticket, = svc.on_records_persisted(dataset_name=DS, rule_id="rule", record_ids=["i0000"], items=[{}])
    assert store.get_job(ticket)["waitingMaintenance"]
    path = tmp_path / "release.json"
    path.write_text(json.dumps(snapshot(tmp_path, "next")))
    args = ["rollback", "--release-id", "base"] if rollback else ["publish", "--release-json", str(path)]
    subprocess.run([sys.executable, "scripts/v4_review_cli.py", *args, "--store-dir", str(store.data_dir),
                    "--operator", "test", "--profile-id", pid], check=True, stdout=subprocess.DEVNULL)
    assert not store.get_profile_maintenance_state(pid)["maintenanceJobId"]
    asyncio.run(drain(svc))
    assert store.get_job(ticket)["succeeded"] == 1
    _assert_a10_pass(store.db_path, pid)


@pytest.mark.asyncio
async def test_shared_concurrency_later_block_failure_and_redo(tmp_path):
    svc, pid = setup(tmp_path)
    pending = asyncio.Event()
    original = svc._transport.handle_async_request
    active = peak = 0

    async def delayed(request):
        nonlocal active, peak
        if request.method != "POST":
            return await original(request)
        if "手提包 32" in request.content.decode():
            pending.set()
            return httpx.Response(503)
        active += 1
        peak = max(active, peak)
        if "手提包 0" in request.content.decode():
            await asyncio.wait_for(pending.wait(), 5)
        await asyncio.sleep(.01)
        active -= 1
        return await original(request)

    svc._transport.handle_async_request = delayed
    records = [entry(i) for i in range(64)]
    result = await svc.process_batch(profile_id=pid, items=records)
    assert pending.is_set() and peak <= 8 and svc.v4.pool.blocks.peak == 2
    assert result["status"] == "paused" and result["resumeCursor"]["after"] == 0
    assert not query(svc.store, "SELECT 1 FROM pi_items")
    svc._transport.handle_async_request = original
    done = await svc.resume_job(result["jobId"], wait_for_completion=True)
    assert done["succeeded"] == 64
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_endpoint_reclaimed_and_isolated_faults(tmp_path):
    from product_intel.v4_fault_injection import _build_llm_fault_outcome

    svc, pid = setup(tmp_path)
    endpoint = svc._transport
    send = endpoint.handle_async_request
    faults = iter(["http_500", "truncation", "schema_reject", "bad_json", "timeout", "disconnect", "ok"])

    async def mixed(request):
        if request.method == "POST":
            fault = next(faults)
            if fault == "disconnect":
                raise httpx.ConnectError("session gone", request=request)
            if fault != "ok":
                return _build_llm_fault_outcome(fault, request)
        return await send(request)

    endpoint.handle_async_request = mixed
    result = await svc.process_batch(profile_id=pid, concurrency=1, items=[entry(i) for i in range(7)])
    assert result["failedItems"] == 6 and result["succeededItems"] == 1, result
    assert len(svc.store.get_job(result["jobId"])["jobParams"]["attempts"]) == 6
    for failure in (httpx.ReadTimeout, httpx.ConnectError):
        async def reclaimed(request):
            if request.method == "POST":
                endpoint.healthy = False
                raise failure("unavailable", request=request)
            return await send(request)

        endpoint.handle_async_request = reclaimed
        probes = svc.v4.pool.probes
        job = await svc.process_batch(profile_id=pid, items=[entry(6)], bypass_cache=True)
        assert job["status"] == "paused" and job["pendingItems"] == 1
        assert svc.v4.pool.probes == probes + 4
        assert query(svc.store, "SELECT last_attempt_status FROM pi_items WHERE source_record_id='i0006'") == [
            {"last_attempt_status": "completed"}]
        endpoint.healthy = True
        endpoint.handle_async_request = send
        done = await svc.resume_job(job["jobId"], wait_for_completion=True)
        assert done["succeeded"] == 1 and done["processed"] == 1
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


@pytest.mark.asyncio
async def test_rule_priority_orphan_and_bad_intake(tmp_path):
    svc, pid = setup(tmp_path)
    store = svc.store
    populate(svc.desktop_store, 2)
    specific = store.create_binding(dict(profileId=pid, datasetName=DS, ruleId="rule", textFields=["title"],
                                         imageFields=[], autoTrigger=True, enabled=True))
    svc.bind_event_loop(asyncio.get_running_loop())
    svc.v4.start()
    with pytest.raises(ValueError):
        svc.on_records_persisted(dataset_name=DS, rule_id="rule", record_ids=[""], items=[{}])
    ticket, = svc.on_records_persisted(dataset_name=DS, rule_id="rule", record_ids=["i0000"], items=[{}])
    assert store.get_job(ticket)["bindingId"] == specific["id"]
    await svc.v4.poll()
    await svc.v4.drain()
    assert store.get_job(ticket)["status"] == "completed"
    assert query(store, "SELECT count(*) n FROM pi_items")[0]["n"] == 2
    assert not query(store, "SELECT 1 FROM pi_v4_inbox WHERE kind='debt'")
    with pytest.raises(jobs.Conflict):
        await svc.start_dataset_batch(profile_id=pid, dataset_name=DS)
    await svc.close()



def run_window_child(path, pipe, pid, point):
    async def run():
        svc = reopen(path.parent)
        finish = v4_attempts.finish
        endpoint = svc._transport
        endpoint._fault_injector = lambda body, n: httpx.Response(503) if n == 257 else None

        def interrupted(store, *args, **kwargs):
            if kwargs["http_status"] == 503 and point == "received":
                barrier(pipe, point)
            outcome = finish(store, *args, **kwargs)
            if kwargs["http_status"] == 503:
                barrier(pipe, point)
            return outcome

        with patch.object(v4_attempts, "finish", interrupted):
            await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, limit=513,
                                          wait_for_completion=True, concurrency=1)
    asyncio.run(run())


def accounting(svc):
    store = svc.store
    return dict(
        items=query(store, """SELECT item_key,routed_category,status,last_attempt_status,attributes_json
            FROM pi_items ORDER BY item_key"""),
        members=query(store, """SELECT o.item_key,o.attr_code,g.group_code,a.normalized_alias
            FROM pi_item_observations o JOIN pi_attr_aliases a ON a.id=o.alias_id
            JOIN pi_attr_groups g ON g.id=a.group_id ORDER BY 1,2,3,4"""),
        groups=query(store, """SELECT attr_code,group_code,status,hit_count FROM pi_attr_groups
            WHERE hit_count>0 ORDER BY 1,2"""),
        aliases=query(store, """SELECT attr_code,normalized_alias,hit_count FROM pi_attr_aliases
            WHERE hit_count>0 ORDER BY 1,2"""),
        totals=query(store, "SELECT attr_code,status,group_count FROM pi_v4_group_totals ORDER BY 1,2"))


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["received", "persisted"])
async def test_page_two_endpoint_sigkill_vs_uninterrupted(tmp_path, point):
    svc, pid = setup(tmp_path)
    control, ref = setup(tmp_path / "control")
    for service in (svc, control):
        for b in service.store.list_bindings():
            service.store.update_binding(b["id"], {"autoTrigger": False})
        populate(service.desktop_store, 513)
        with closing(service.desktop_store._connect()) as db, db:
            db.executemany("UPDATE emitted_records SET payload_json=? WHERE id=?",
                           [(json.dumps(item(i % 9)), f"i{i:04}") for i in range(513)])
    proc, pipe = spawn(run_window_child, svc.store, pid, point)
    kill_at(proc, pipe, point)
    jid = jobs.active_jobs(svc.store)[0]["id"]
    before = svc.store.get_job(jid)
    assert before["resumeCursor"]["after"][-1] == "i0255" and before["resumeCursor"]["remaining"] == 257
    assert len(accounting(svc)["items"]) == 256
    svc = reopen(tmp_path)
    svc.v4.start()
    paused = svc.store.get_job(jid)
    assert paused["status"] == "paused" and paused["processed"] == 256
    ref_key, = paused["jobParams"]["attempts"]
    call = paused["jobParams"]["attempts"][ref_key]
    assert call["status"] == ("failed" if point == "persisted" else "unknown")
    assert bool(v4_attempts.failure_prediction(call)) == (point == "persisted")
    done = await svc.resume_job(jid, wait_for_completion=True)
    clean = await control.start_dataset_batch(profile_id=ref, dataset_name=DS, limit=513,
                                               wait_for_completion=True, concurrency=1)
    assert done["processed"] == 257 and done["resumeCursor"]["remaining"] == 0
    assert done["jobParams"]["high"] == clean["jobParams"]["high"]
    for name in (*jobs.COUNTERS, "after", "block", "eof"):
        assert done["resumeCursor"][name] == clean["resumeCursor"][name]
    retry, = done["jobParams"]["attempts"].values()
    assert retry["redoOf"] == ref_key and retry["committed"] and retry["status"] == "ok"
    assert accounting(svc) == accounting(control)
    for service, profile in ((svc, pid), (control, ref)):
        _assert_a10_pass(service.store.db_path, profile)
        await service.close()


@pytest.mark.asyncio
async def test_scan_does_not_starve_behind_saturated_gpu_pages_and_blocks(tmp_path):
    svc, pid = setup(tmp_path)
    store = svc.store
    source = svc.desktop_store
    populate(source, 300)
    with closing(source._connect()) as db, db:
        db.executemany("UPDATE emitted_records SET payload_json=? WHERE id=?",
                       [(json.dumps(item(i)), f"i{i:04}") for i in range(300)])
    bindings = store.list_bindings()
    binding = next(b for b in bindings if b["datasetName"] == DS)
    scope = auto_scope(binding, bindings)
    _, _, config, _ = svc.v4.context(pid)

    gate = asyncio.Event()
    saturated = asyncio.Event()

    async def hold_gpu_slot():
        async with svc.v4.pages:
            async with svc.v4.pool.blocks.take(False):
                if svc.v4.pages.locked() and svc.v4.pool.blocks.active == 4:
                    saturated.set()
                await gate.wait()

    holders = [asyncio.create_task(hold_gpu_slot()) for _ in range(4)]
    try:
        await asyncio.wait_for(saturated.wait(), timeout=2.0)
        assert svc.v4.pages.locked() and svc.v4.pool.blocks.active == 4

        start_iso = jobs.utc_now_iso()
        upper = await asyncio.to_thread(source.emitted_window, dataset_name=(DS,), by_id=True)
        scan_jid = windows.start_window(store, source, scope, config, kind="scan",
                                        force=True, scan_bound=(start_iso, upper))
        assert scan_jid
        await asyncio.wait_for(svc.v4._scan([scan_jid], (DS,), config), timeout=2.0)
        wm = windows.watermarks(store, scope)
        assert wm["scanned"]["scanned"] == 300
        assert len(wm["debts"]) == 300
    finally:
        gate.set()
        await asyncio.gather(*holders)
        await svc.close()


def test_resolve_and_debt_queries_use_idx_v4_inbox_debt(tmp_path):
    svc, pid = setup(tmp_path)
    store = svc.store
    with store._borrow_readonly_conn() as conn:
        for sql, params in [
            (
                """UPDATE pi_v4_inbox SET kind='resolved',
                   payload_json=json_set(payload_json,'$.settledAt',?,'$.settledDigest',?)
                   WHERE stream_key=? AND record_id IS NOT NULL AND record_id=? AND kind='debt' AND +created_at<=?""",
                ("2026-12-17T00:00:00+00:00", "d1", "sk1", "r1", "2026-12-17T00:00:00+00:00"),
            ),
            (
                """SELECT 1 FROM pi_v4_inbox WHERE stream_key=? AND record_id IS NOT NULL AND record_id=?
                   AND kind='debt' AND (+created_at<=? OR +round_id=?) LIMIT 1""",
                ("sk1", "r1", "2026-12-17T00:00:00+00:00", "job_1"),
            ),
            (
                """SELECT d.job_id FROM pi_v4_inbox d JOIN pi_v4_inbox q
                   ON q.ticket_id=d.job_id AND q.part_no=0 AND q.kind='queued'
                   WHERE d.stream_key=? AND d.record_id IS NOT NULL AND d.record_id=? AND d.kind='debt'
                     AND json_extract(d.payload_json,'$.inputDigest')=? LIMIT 1""",
                ("sk1", "r1", "d1"),
            ),
        ]:
            plan = " ".join(str(r[-1]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())
            assert "idx_v4_inbox_debt" in plan, plan
            assert "idx_v4_inbox_watermark" not in plan, plan


def test_resources_default_and_env_override_slots(tmp_path, monkeypatch):
    monkeypatch.delenv("PRODUCT_INTEL_V4_PRIMARY_SLOTS", raising=False)
    monkeypatch.delenv("PRODUCT_INTEL_V4_SECONDARY_SLOTS", raising=False)
    svc_default, _ = setup(tmp_path / "def")
    assert svc_default.v4.pool.MODEL_SLOTS == 8
    assert svc_default.v4.pool.primary_slots == 8
    assert svc_default.v4.pool.secondary_slots == 8

    monkeypatch.setenv("PRODUCT_INTEL_V4_PRIMARY_SLOTS", "24")
    monkeypatch.setenv("PRODUCT_INTEL_V4_SECONDARY_SLOTS", "12")
    svc_scaled, _ = setup(tmp_path / "scaled")
    assert svc_scaled.v4.pool.MODEL_SLOTS == 8
    assert svc_scaled.v4.pool.primary_slots == 24
    assert svc_scaled.v4.pool.secondary_slots == 12


