"""V4.2 ledger, crash recovery, review and offline parity using invented inputs only."""
import asyncio
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from backend.store import DesktopStore
from product_intel import v4_attempts as attempts, v4_jobs as jobs, v4_review_release as review
from product_intel.mock_model import MockModelTransport
from product_intel.model_client import ModelClient
from product_intel.offline_eval import load_records_from_local_store, run_offline_eval_v4
from product_intel.replay_bundle import ReplayBundle, ReplayInputConflictError, ReplayIntegrityError
from product_intel.service import ProductIntelService
from product_intel.v4_export import (
    export_v4_group_index_from_sqlite, export_v4_predictions_from_sqlite, result_to_prediction_record,
)
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_profile import V4_VISUAL_PROFILE_DIR, import_v4_bundle_to_store, load_v4_bundle_from_dir
from test_product_intel_v4_m2_phase_a import _assert_a10_pass
from test_product_intel_v4_m2_phase_c import _preview_args
from test_product_intel_v4_m3 import barrier, kill_at, spawn
from test_product_intel_v4_m4_completion import (
    OTHER, SCHEMA_NAME, SETTINGS, URL, listing, mutate, png, schema,
)

DS = "std_sku_products"
BASE = dict(releaseId="m4-base")
NEXT = dict(releaseId="m4-next", approvedRules=[
    dict(ruleId="fictional-blue", attrCode="color", surface="云星", targetConceptId="color_blue"),
])


def reopen(folder, transport=None):
    return ProductIntelService(folder, desktop_store=DesktopStore(folder / "source"),
                               transport=transport or MockModelTransport())


def setup(folder, *, transport=None, bundle=None):
    svc = reopen(folder, transport)
    store = svc.store
    profile, compiled = import_v4_bundle_to_store(store, bundle or load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))
    pid = profile["id"]
    store.update_settings(SETTINGS)
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version, items=[],
                    m2_release=compile_m2_release(BASE, profile=compiled), seed_declared_groups=True)
    return svc, pid


def get_row(svc, rid="invented"):
    with svc.store._borrow_readonly_conn() as db:
        return db.execute("SELECT * FROM pi_items WHERE source_record_id=?", (rid,)).fetchone()


def flip(svc, pid, *, rollback=False):
    args = dict(target_release_id=BASE["releaseId"]) if rollback else dict(release_snapshot=NEXT)
    approved = _preview_args(svc.store, pid, **args)
    publish = review.rollback_review_release if rollback else review.publish_review_release
    return publish(svc.store, profile_id=pid, operator="test", **approved, **args)


async def test_visual_projection_and_rollback(tmp_path):
    svc, pid = setup(tmp_path)
    item = listing(title="云星 双肩包")
    batch = await svc.process_batch(profile_id=pid, items=[item, item])
    assert batch["succeededItems"] == 2 and batch["callStats"]["imageTriggeredCount"] == 1
    assert batch["callStats"]["cpuRoutedCount"] == 1
    job = svc.store.get_job(batch["jobId"])
    assert job["imageTriggeredCount"] == 1 and job["jobParams"]["attemptCount"] == 3
    row = get_row(svc)
    before = json.loads(row["trace_json"])
    assert before["visual"]["slots"]["color"]["applied"] and row["image_triggered"]
    assert URL not in row["trace_json"] and "data:image" not in row["trace_json"]
    assert review.restore_m1_entry(row)["result"]["attributes"]["color"]["status"] == "missing"
    await svc.close()
    svc.store.close()

    svc = reopen(tmp_path)
    cached = await svc.process_batch(profile_id=pid, items=[item])
    assert cached["items"][0]["cacheHit"]
    assert cached["callStats"]["cpuRoutedCount"] == cached["callStats"]["cpuRoutedRate"] == 0
    assert flip(svc, pid)["equivalenceCheck"]["equivalent"]
    row = get_row(svc)
    assert row["image_triggered"] and json.loads(row["attributes_json"])["color"]["m2RuleFilled"]
    trace = json.loads(row["trace_json"])
    assert trace["visual"]["slots"]["color"]["projectionReason"] == "approved_alias"
    assert trace["visualEvidenceDigest"] == before["visualEvidenceDigest"] and trace["calls"] == before["calls"]
    unseen = dict(item, recordId="unseen")
    new = await svc.process_batch(profile_id=pid, items=[unseen])
    assert "color" not in new["items"][0]["trace"]["visual"]["eligibleCodes"]
    count = svc._transport.call_count
    assert flip(svc, pid, rollback=True)["equivalenceCheck"]["equivalent"]
    row = get_row(svc)
    assert row["image_triggered"] and json.loads(row["trace_json"])["visual"] == before["visual"]
    assert json.loads(row["attributes_json"])["color"]["source"] == "image"
    unseen_row = get_row(svc, "unseen")
    assert json.loads(unseen_row["attributes_json"])["color"]["status"] == "missing"
    assert json.loads(unseen_row["trace_json"])["visual"]["slots"]["color"]["projectionReason"] == "unobserved"
    assert count == svc._transport.call_count
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


async def test_bad_visual_receipt_manual_and_effective_snapshot(tmp_path):
    svc, pid = setup(tmp_path)
    item = listing()
    good = await svc.process_batch(profile_id=pid, items=[item])
    effective = get_row(svc)
    assert good["items"][0]["calls"]["calls4bImage"] == 1
    assert good["items"][0]["calls"]["calls9bVisual"] == 1
    assert svc.store.get_job(good["jobId"])["imageTriggeredCount"] == 1
    assert svc.store.get_job(good["jobId"])["jobParams"]["attemptCount"] == 4
    await svc.close()
    svc.store.close()

    last = None
    for _ in range(3):
        broken = MockModelTransport(fault_injector=mutate(lambda a: a["color"].update(bbox=[1, 1, 1, 9])))
        svc = reopen(tmp_path, broken)
        result = await svc.process_batch(profile_id=pid, items=[item, item], bypass_cache=True)
        assert result["failedItems"] == 2 and result["callStats"]["calls9bTotal"] == 2
        params = svc.store.get_job(result["jobId"])["jobParams"]
        (ref, failed), = params["attempts"].items()
        assert failed.get("redoOf") == last and failed["step"] == "visual" and failed["httpStatus"] == 200
        assert failed["errorType"] == "schema_error" and failed["status"] == "failed"
        assert failed["committed"] and params["failures"] == 1
        assert attempts.failure_prediction(failed) == result_to_prediction_record(result["items"][0])
        last = ref
        await svc.close()
        svc.store.close()

    svc = reopen(tmp_path)
    result = await svc.process_batch(profile_id=pid, items=[item], bypass_cache=True)
    assert result["resumeCursor"]["manual"] == 1 and not svc._transport.requests
    assert attempts.manual_review(svc.store, pid)[0]["failureCount"] == 3
    row = get_row(svc)
    assert row["last_attempt_status"] == "failed"
    for column in ("attributes_json", "groups_json", "trace_json", "image_triggered", "last_success_release_id"):
        assert row[column] == effective[column]
    assert flip(svc, pid)["equivalenceCheck"]["equivalent"]
    assert get_row(svc)["last_attempt_status"] == "failed"
    prediction, = export_v4_predictions_from_sqlite(svc.store.db_path, profile_id=pid, out_path=tmp_path / "pred")
    assert prediction["category"] == prediction["item_status"] == "FAILED" and not prediction["groups"]
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


async def test_disabled_images_and_changed_source(tmp_path):
    svc, pid = setup(tmp_path)
    source = svc.desktop_store
    def put(payload, key):
        with closing(source._connect()) as db, db:
            db.execute("""INSERT OR REPLACE INTO emitted_records
                (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,
                 emitted_at,cache_refs_json)
                VALUES('invented','run','rule','name','node',?,1,?,'[]','2026-01-01T00:00:00Z',?)""",
                       (DS, json.dumps(payload), json.dumps([{"key": key}])))

    put(listing()["item"], "ref1")
    for query in (dict(record_ids=["invented"]), dict(dataset=DS)):
        local, = load_records_from_local_store(tmp_path / "source", local_only=True, **query)
        assert local["ruleId"] == "rule" and local["cacheRefs"] == [{"key": "ref1"}]

    async def run(images=True):
        return await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, limit=0,
                                             use_images=images, wait_for_completion=True)
    closed = await run(False)
    assert closed["succeeded"] == 1 and closed["imageTriggeredCount"] == 0
    assert json.loads(get_row(svc)["trace_json"])["visual"]["image"]["status"] == "not_attempted"
    assert (await run(False))["cacheHitCount"] == 1
    assert (await run())["imageTriggeredCount"] == 1
    assert (await run())["cacheHitCount"] == 1
    put(listing()["item"], "ref2")
    assert (await run())["imageTriggeredCount"] == 1
    put(dict(title="云星 运动鞋", image_url=URL), "ref2")
    assert (await run())["imageTriggeredCount"] == 1
    assert get_row(svc)["routed_category"] == "鞋靴"
    with svc.store._borrow_readonly_conn() as conn:
        assert not conn.execute("SELECT 1 FROM pi_item_observations WHERE attr_code='bag_style'").fetchone()
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


def kill_during_visual(folder, pipe, pid):
    async def run():
        def interrupt(body, _):
            if schema(body)["name"] == SCHEMA_NAME:
                barrier(pipe, "visual")

        svc = reopen(folder, MockModelTransport(fault_injector=interrupt))
        await svc.process_batch(profile_id=pid, items=[listing()])
    asyncio.run(run())


async def test_visual_unknown_and_late_receipt(tmp_path):
    svc, pid = setup(tmp_path)
    proc, pipe = spawn(kill_during_visual, svc.store, pid)
    kill_at(proc, pipe, "visual")
    job_id = jobs.active_jobs(svc.store)[0]["id"]
    old = jobs.read_run(svc.store, job_id)
    assert not get_row(svc)
    svc.v4.orphans.add(job_id)
    svc.v4.recover()
    stopped = svc.store.get_job(job_id)
    assert stopped["status"] == "paused" and not stopped["processed"]
    receipts = stopped["jobParams"]["attempts"]
    assert len(receipts) == 4
    ref, = [key for key, call in receipts.items() if call["status"] == "unknown"]
    assert receipts[ref]["step"] == "visual"
    with pytest.raises(jobs.Conflict):
        attempts.finish(svc.store, old, ref.split("/"), status="ok")
    resumed = await svc.v4.resume(stopped, True)
    assert resumed["succeeded"] == resumed["imageTriggeredCount"] == 1
    for call in resumed["jobParams"]["attempts"].values():
        assert call["status"] == "ok" and call["step"] == receipts[call["redoOf"]]["step"]
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


async def test_record_trial_reproject_cold_and_reexport(tmp_path):
    rows = [
        dict(id="cold", datasetName=DS, ruleId="fictional", payload=listing(title="云星 双肩包")["item"],
             text="夜星", images=[URL, OTHER], expectedImageSha256ByIndex={"0": sha256(png()).hexdigest()},
             cacheRefs=[dict(key="beta", size=10)]),
        dict(id="failure", datasetName=DS, payload={"title": "云星 双肩包"}, images=[OTHER]),
        dict(id="silent", datasetName=DS, payload={"title": "座钟"}),
    ]
    path = tmp_path / "events.db"
    opts = dict(v4_profile_dir=V4_VISUAL_PROFILE_DIR, m2_release_path=BASE, include_images=True)
    def serve(req):
        return httpx.Response(200, content=png() if str(req.url) == URL else b"broken")

    first = await run_offline_eval_v4(**opts, records=rows, mode="mock", record_db_path=path,
                                     image_transport=httpx.MockTransport(serve), persist_result=False,
                                     export_predictions_path=tmp_path / "dry")
    assert first["summary"]["failedRecords"] == 1
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        for i, release in enumerate([BASE, NEXT]):
            work = tmp_path / str(i)
            result = await run_offline_eval_v4(
                **dict(opts, m2_release_path=release), mode="replay", replay_db_path=path,
                work_dir=work, keep_work_dir=True, strict_manifest_records=True, visual_plan_release=BASE,
                export_predictions_path=work / "out", export_group_index_path=work / "groups",
            )
            assert result["replayParity"]["matchedRecords"] == 3 and result["callStats"] == first["callStats"]
            db = work / "product_intel.db"
            with closing(sqlite3.connect(db)) as conn:
                pid, = conn.execute("SELECT id FROM pi_profiles").fetchone()
                trace, = conn.execute("SELECT trace_json FROM pi_items WHERE source_record_id='cold'").fetchone()
            plan = json.loads(trace)["visual"]
            assert plan["planningReleaseId"] == BASE["releaseId"]
            assert plan["slots"]["color"]["applied"] == (i == 0)
            export_v4_group_index_from_sqlite(db, profile_id=pid, out_json_path=work / "groups-again")
            export_v4_predictions_from_sqlite(db, profile_id=pid, out_path=work / "again")
            assert (work / "again").read_bytes() == (work / "out").read_bytes()
            assert (work / "groups").read_bytes() == (work / "groups-again").read_bytes()
            if not i:
                assert (work / "out").read_bytes() == (tmp_path / "dry").read_bytes()
            _assert_a10_pass(db, pid)

    for change in (dict(ruleId="changed"), dict(text="changed"), dict(images=[OTHER, URL]),
                   dict(cacheRefs=[dict(key="next")]), dict(payload=dict(reversed(rows[0]["payload"].items())))):
        with pytest.raises(ReplayInputConflictError):
            await run_offline_eval_v4(**opts, mode="replay", replay_db_path=path, records=[dict(rows[0], **change)])
    with pytest.raises(ReplayIntegrityError):
        await run_offline_eval_v4(**opts, mode="replay", replay_db_path=path, default_model_name="wrong")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE visual_attempts SET started_at='altered'")
    with pytest.raises(ReplayIntegrityError, match="history"):
        ReplayBundle.open_readonly(path)


async def test_service_v2_retries_and_offline_replay(tmp_path):
    # A committed text failure followed by a successful redo. A single selected
    # whole attempt must reproduce the T penalty and V request in an empty DB.
    def truncate(body, index):
        if index == 1:
            return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": " " * 130}}]})

    mock = MockModelTransport(fault_injector=truncate)
    svc, pid = setup(tmp_path / "live", transport=mock)
    item = listing(title="云星 双肩包")
    path = tmp_path / "record.db"
    with closing(ReplayBundle.open_for_record(path)) as writer:
        svc.v4.pool.model = ModelClient(svc.store.get_settings(include_secrets=True), transport=mock, replay_bundle=writer)
        failed = await svc.process_batch(profile_id=pid, items=[item])
        assert failed["failedItems"] == 1 and failed["items"][0]["failedStep"] == "text_extract"
        good = await svc.process_batch(profile_id=pid, items=[item])
        assert good["succeededItems"] == 1
        assert mock.requests[1]["frequency_penalty"] == .25 and "frequency_penalty" not in mock.requests[2]
        writer.seal_manifest(expected_record_ids=["invented"])
    await svc.close()
    with closing(sqlite3.connect(path)) as conn:
        records = conn.execute("SELECT receipts_json FROM visual_attempts ORDER BY attempt_id").fetchall()
        first, second = (json.loads(r[0]) for r in records)
        assert first["text_extract"]["status"] == "failed"
        assert second["text_extract"]["redoOf"] == "/".join(first["text_extract"]["receipt"])
        assert second["image_fetch"]["consumer"] == "visual" and "redoOf" not in second["visual"]
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        cold = await run_offline_eval_v4(
            mode="replay", replay_db_path=path, v4_profile_dir=V4_VISUAL_PROFILE_DIR, m2_release_path=BASE,
            default_model_name=SETTINGS["defaultModel"]["model"], advanced_model_name=SETTINGS["advancedModel"]["model"],
            export_predictions_path=tmp_path / "pred.jsonl",
        )
    assert cold["replayParity"]["matchedRecords"] == 1
    assert json.loads((tmp_path / "pred.jsonl").read_text()) == result_to_prediction_record(good["items"][0])
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM record_events WHERE attempt_id=1")
    with pytest.raises(ReplayIntegrityError):
        ReplayBundle.open_readonly(path)


async def test_rule_specific_order_and_no_cache_collision(tmp_path):
    snapshot = load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR)
    default = next(b for b in snapshot["bindings"] if b["datasetName"] == DS)
    snapshot["bindings"].append(dict(default, ruleId="r2", textFields=["other", "name"],
                                     imageFields=["front", "back"], fieldContracts={"ignoreFields": ["name"]}))
    svc, pid = setup(tmp_path, bundle=snapshot)
    item = dict(sourceDataset=DS, recordId="invented", ruleId="r2", text="附注",
                item=dict(name="运动鞋", title="腕表", other="云星 双肩包", front=OTHER, back=URL),
                images=[URL], cacheRefs=[{"key": "a", "part": 1}])
    result = await svc.process_batch(profile_id=pid, items=[item])
    assert result["items"][0]["category"] == "箱包"
    row = get_row(svc)
    assert list(json.loads(row["bound_fields_json"])) == ["other"]
    assert json.loads(row["input_images_json"]) == [URL, OTHER]
    assert json.loads(row["trace_json"])["bindingRuleId"] == "r2"
    hit = await svc.process_batch(profile_id=pid, items=[dict(item, cacheRefs=[{"part": 1, "key": "a"}])])
    assert hit["items"][0]["cacheHit"] and not hit["callStats"]["calls9bTotal"]
    conflict = await svc.process_batch(profile_id=pid, items=[dict(item, images=[OTHER])], bypass_cache=True)
    assert conflict["status"] == "paused" and "Conflicting explicit input" in conflict["reason"]
    assert flip(svc, pid)["equivalenceCheck"]["equivalent"]
    await svc.close()


async def test_image_and_model_503_have_different_outcomes(tmp_path):
    svc, pid = setup(tmp_path)
    endpoint = svc._transport
    original = endpoint.handle_async_request

    async def http(request):
        if request.url.host == "synthetic.invalid":
            return httpx.Response(503) if str(request.url) == URL else httpx.Response(200, content=png((90, 130)))
        return await original(request)

    endpoint.handle_async_request = http
    result = await svc.process_batch(profile_id=pid, items=[listing(), dict(listing(), recordId="small", images=[OTHER])])
    assert result["status"] == "completed" and result["failedItems"] == 1 and not svc.v4.pool.outage
    assert result["items"][1]["trace"]["visual"]["image"]["status"] == "size_gate_skipped"
    job = svc.store.get_job(result["jobId"])
    assert job["jobParams"]["requestCounts"]["image_fetch"] == {"failed": 1, "ok": 1}
    failure, = job["jobParams"]["attempts"].values()
    assert failure["step"] == "image_fetch" and failure["httpStatus"] == 503 and failure["consumer"] == "route"

    endpoint.handle_async_request = original
    endpoint._fault_injector = lambda b, _: httpx.Response(503) if schema(b)["name"] == SCHEMA_NAME else None
    stopped = await svc.process_batch(profile_id=pid, items=[listing()])
    assert stopped["status"] == "paused" and not stopped["items"]
    old = svc.store.get_job(stopped["jobId"])
    visual, = [c for c in old["jobParams"]["attempts"].values() if c["step"] == "visual"]
    assert visual["status"] == "failed" and not visual["committed"] and visual["httpStatus"] == 503
    assert old["processed"] == 0 and get_row(svc)["status"] == "failed"
    endpoint._fault_injector = None
    done = await svc.v4.resume(old, True)
    assert done["succeeded"] == done["imageTriggeredCount"] == 1
    assert get_row(svc)["status"] == "completed"
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


async def test_late_visual_after_publication_and_source_edit(tmp_path):
    svc, pid = setup(tmp_path)
    original = svc._transport.handle_async_request
    changed = False
    async def publish(request):
        nonlocal changed
        if request.method == "POST" and schema(json.loads(request.content))["name"] == SCHEMA_NAME and not changed:
            changed = True
            await asyncio.to_thread(flip, svc, pid)
        return await original(request)

    svc._transport.handle_async_request = publish
    result = await svc.process_batch(profile_id=pid, items=[listing(title="云星 双肩包")])
    item, = result["items"]
    assert item["m2ReleaseId"] == NEXT["releaseId"]
    assert item["trace"]["visual"]["planningReleaseId"] == BASE["releaseId"]
    assert item["trace"]["visual"]["slots"]["color"]["projectionReason"] == "approved_alias"
    assert item["attributes"]["color"]["m2RuleFilled"] and svc._transport.call_count == 2
    assert flip(svc, pid, rollback=True)["equivalenceCheck"]["equivalent"]
    assert json.loads(get_row(svc)["attributes_json"])["color"]["source"] == "image"

    source = svc.desktop_store
    with closing(source._connect()) as db, db:
        db.execute("""INSERT INTO emitted_records
            (id,run_id,rule_id,rule_name,node_id,dataset_name,record_index,payload_json,deliveries_json,emitted_at)
            VALUES('moved','run','rule','name','node',?,1,?,'[]','2026-01-01T00:00:00Z')""",
                   (DS, json.dumps(dict(title="云星 双肩包", image_url=URL))))
    sent = []
    async def move(request):
        if request.url.host == "synthetic.invalid":
            sent.append(str(request.url))
            if len(sent) == 1:
                with closing(source._connect()) as db, db:
                    db.execute("UPDATE emitted_records SET payload_json=? WHERE id='moved'",
                               (json.dumps(dict(title="云星 运动鞋", image_url=OTHER)),))
        return await original(request)

    svc._transport.handle_async_request = move
    job = await svc.start_dataset_batch(profile_id=pid, dataset_name=DS, wait_for_completion=True)
    assert job["succeeded"] == 1 and sent == [URL, OTHER]
    assert get_row(svc, "moved")["routed_category"] == "鞋靴"
    assert all(not call["committed"] for call in job["jobParams"]["attempts"].values())
    _assert_a10_pass(svc.store.db_path, pid)
    await svc.close()


async def test_replay_stage_two_trial_without_extended_manifest(tmp_path):
    # Reproduce the earlier v2 writer. It sealed switches and semantic results
    # but only the selected attempt had an integrity digest.
    path = tmp_path / "old.db"
    opts = dict(v4_profile_dir=V4_VISUAL_PROFILE_DIR, m2_release_path=BASE, include_images=True)
    record = dict(id="old", datasetName=DS, payload=listing()["item"], images=[URL])
    old_scope = ReplayBundle.record_scope

    def legacy_scope(writer, rid, **kwargs):
        kwargs["input_record"].pop("effectiveBinding", None)
        return old_scope(writer, rid, **kwargs)

    with patch.object(ReplayBundle, "bind_visual_run", return_value=None), \
            patch.object(ReplayBundle, "record_scope", legacy_scope):
        await run_offline_eval_v4(**opts, mode="mock", records=[record], record_db_path=path,
                                  persist_result=False, export_predictions_path=tmp_path / "old")
    with closing(ReplayBundle.open_readonly(path)) as reader:
        assert "visual_run" not in reader.manifest
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        replay = await run_offline_eval_v4(
            **opts, mode="replay", replay_db_path=path, strict_manifest_records=True,
            export_predictions_path=tmp_path / "new",
        )
    assert replay["replayParity"]["matchedRecords"] == 1
    assert (tmp_path / "new").read_bytes() == (tmp_path / "old").read_bytes()


async def test_sealed_partial_resume_preserves_unknown_prefix(tmp_path):
    source = tmp_path / "partial.db"
    dest = tmp_path / "complete.db"
    svc, pid = setup(tmp_path / "live")
    def bind(writer):
        svc.v4.pool.model = ModelClient(svc.store.get_settings(include_secrets=True), transport=svc._transport,
                                        replay_bundle=writer)

    with closing(ReplayBundle.open_for_record(source)) as writer:
        bind(writer)
        item = listing()
        assert (await svc.process_batch(profile_id=pid, items=[item]))["succeededItems"] == 1
        with pytest.raises(RuntimeError, match="interrupted"):
            with writer.record_scope("prefix", input_record={"id": "prefix"}, auto_commit=False) as ctx:
                ctx.stage_event(event_kind="image", logical_call="v4.route", payload=dict(status="not_attempted"))
                raise RuntimeError("interrupted")
        writer.seal_manifest(expected_record_ids=["invented"], extra={"partial": True})
    original = source.read_bytes()
    with closing(ReplayBundle.open_readonly(source)) as reader, closing(reader.resume_visual_recording(dest)) as writer:
        bind(writer)
        item["recordId"] = "prefix"
        assert (await svc.process_batch(profile_id=pid, items=[item]))["succeededItems"] == 1
        writer.seal_manifest(expected_record_ids=["invented", "prefix"])
    assert source.read_bytes() == original
    with closing(ReplayBundle.open_readonly(dest)) as complete:
        assert len(complete.get_committed_record_events("prefix")) == 4
        with closing(sqlite3.connect(dest)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM record_events WHERE record_id='prefix'").fetchone()[0] == 5
    await svc.close()
