"""M3 capacity regressions with fictional inputs and no external services."""

import asyncio
import json
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from product_intel.model_client import ModelClient, ModelJsonParseError, ModelSchemaError
from product_intel.replay_bundle import ReplayBundle
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.v4_profile import load_v4_bundle_from_dir
from product_intel.v4_visual import build_visual_request, extract_visual
from scripts.m3_capacity import source
from scripts.m3_capacity.__main__ import LEGACY_REVISION, parser, record, repair_directory
from scripts.m3_capacity.bill import calculate, demand, events, pair_calendar, summarize
from scripts.m3_capacity.driver import MODELS, Paused
from scripts.m3_capacity.evidence import exhausted_failures, visual_demand, visual_slots
from scripts.m3_capacity.smoke import check_budget
from scripts.m3_capacity.visual import probe_slots
from scripts.verify_m3_cold import LEX


@pytest.fixture
def paused_scan(tmp_path, monkeypatch):
    from test_product_intel_v4_m2_phase_c import _build_synthetic_bundle
    from test_product_intel_v4_m3 import populate
    from test_product_intel_v4_scheduler import setup, snapshot

    folder = tmp_path / "scan/0001"
    folder.mkdir(parents=True)
    svc, _ = setup(tmp_path)
    populate(svc.desktop_store, 2)
    asyncio.run(svc.close())
    svc.store.close()
    (tmp_path / "pi_store").rename(folder / "store")
    profile, release = tmp_path / "profile.json", tmp_path / "release.json"
    source.save(profile, _build_synthetic_bundle(tmp_path / "synth_lex"))
    source.save(release, snapshot(tmp_path, "base"))
    ids = ["i0000", "i0001"]

    def run(*extra):
        args = parser().parse_args([
            "run", "--work-dir", str(tmp_path), "--m2-release", str(release), "--segments", "scan",
            "--concurrency", "4", "--scan-interval", "43200", *extra,
        ])
        args.fake_ids, args.fixture = ids, tmp_path / "source"
        record(args)

    monkeypatch.setenv("M3_REVISION", LEGACY_REVISION)
    identity = dict(
        allowed=source.ids_hash(ids), fixture=True, profile=source.sha(profile), release=source.sha(release),
        record_db="events.db", commit=LEGACY_REVISION, scan_interval=43200, rounds=2, arrival_seconds=60,
        maintenance=1, source_image_versions=True,
    )
    segment = dict(records=[], count=2, order_sha256=identity["allowed"])
    plan = dict(identity=identity, segments=dict(scan=segment, daily=segment, cycle=segment),
                eligible=2, layers={"fixture": 2}, image_count=0)
    path, digest = tmp_path / "plan.json", tmp_path / "plan.sha256"
    source.save(path, plan)
    digest.write_text(source.sha(path))

    async def pause_on_wait(delay):
        assert delay == 1
        raise Paused("waiting for next round")

    monkeypatch.setattr(asyncio, "sleep", pause_on_wait)
    with pytest.raises(SystemExit) as stopped:
        run()
    assert stopped.value.code == 75
    assert not (folder / "round-2.json").exists()
    first = source.read(folder / "round-1.json")
    assert first["end"] and "deviation" not in first
    assert list(events(folder))[-1]["event"] == "pause"

    # Match the original 348f028 plan schema for the cross-revision resume.
    del identity["source_image_versions"]
    source.save(path, plan)
    digest.write_text(source.sha(path))
    monkeypatch.setenv("M3_REVISION", "executor")
    return run, folder, plan


def test_approved_scan_resume_preserves_frozen_trial(tmp_path, paused_scan, capsys):
    run, folder, plan = paused_scan
    path, digest = tmp_path / "plan.json", tmp_path / "plan.sha256"
    frozen = source.sha(path)
    first = source.read(folder / "round-1.json")
    flags = ["--scan-start-now", "--deviation-ref", "批准提前第二轮"]
    with pytest.raises(ValueError, match="Frozen plan"):
        run()
    with pytest.raises(ValueError, match="Frozen plan"):
        run(*flags, "--scan-interval", "30600")
    with pytest.raises(ValueError, match="--segments scan"):
        run(*flags, "--segments", "scan,stock")
    with pytest.raises(ValueError, match="--deviation-ref"):
        run("--scan-start-now", "--deviation-ref", "  ")
    with pytest.raises(ValueError, match="--scan-start-now"):
        run("--deviation-ref", flags[-1])
    run(*flags)
    assert source.sha(path) == digest.read_text() == frozen
    assert source.read(folder / "round-1.json") == first
    second = source.read(folder / "round-2.json")
    due = datetime.fromisoformat(first["start"]) + timedelta(seconds=43200)
    assert datetime.fromisoformat(second["start"]) < due
    expected = dict(planned_start=due.isoformat(), actual_start=second["start"], ref=flags[-1], revision="executor")
    assert second["deviation"] == expected
    rows = list(events(folder))
    assert [e.get("deviation") for e in rows if e["event"] == "scan_start"] == [None, expected]
    assert [e["revision"] for e in rows if e["event"] == "open"] == [LEGACY_REVISION, "executor"]
    assert source.read(folder / "done.json")["revision"] == "executor"
    bill = source.read(tmp_path / "cost.json")
    assert "已批偏差，P 按计划值保守核算" in capsys.readouterr().out
    for result in (bill["S2"], bill["spec"]["S2"]):
        assert result["deviations"] == [dict(number=2, **expected)]
        assert result["P_measured"] < result["P"] == result["actual"]["P"] == result["high"]["P"] == 43200
    stages = dict(scan=summarize(folder, plan["segments"]["scan"]))
    scans = stages["scan"]["scans"]
    scans[1]["s"] = scans[0]["s"] + 50000
    assert calculate(plan, stages, {})["S2"]["P"] == 50000
    del scans[1]["deviation"]
    scans[1]["s"] = scans[0]["s"] + 30600
    assert calculate(plan, stages, {})["S2"]["P"] == 30600


def test_source_image_versions_follow_order_and_cache_refs():
    from product_intel.v4_checkpoint import input_digest

    params = dict(scope=dict(imageFields=["photos"]), config=dict(images=True))
    urls = ["https://fixture/a", "https://fixture/b"]

    def versions(photos, key):
        row = dict(datasetName="test", id="r", payload=dict(photos=photos), cacheRefs=[dict(key=key)])
        value = input_digest(params, row)
        assert "expectedImageSha256ByIndex" not in row and "imageVersions" not in row
        return value

    original = versions(urls, "v1")
    assert original == versions(urls, "v1")
    assert original != versions(urls[::-1], "v1")
    assert original != versions(urls, "v2")
    assert original != versions(urls[:1], "v1")


def test_visual_trigger_merges_inherited_and_branch_slots_once(tmp_path):
    path = tmp_path / "profile.json"
    attrs = [dict(code=k, imagePolicy="on_missing") for k in ("a", "b", "c", "d")]
    attrs[3]["parseConfig"] = dict(textOnly=True)
    branch = dict(name="sample", routeAttrCode="category", attributes=attrs[1:], disabledAttrCodes=["c"])
    source.save(path, dict(rootAttributes=attrs[:1], branches=[branch]))
    allowed = visual_slots(path, source.sha(path))
    assert allowed == {"sample": {"a", "b"}}
    with pytest.raises(ValueError, match="profile digest"):
        visual_slots(path, "different")

    rows = [dict(id=i, image=i != 1, layer="x" if i < 3 else "y") for i in range(4)]
    result = dict(status="ok", category="sample", slots=list("abcd"), missing=["a"], absent=["b"])
    service = {0: result, 1: result, 2: dict(result, missing=["c", "d"], absent=[]), 3: dict(status="failed")}
    layers = defaultdict(Counter, x=Counter(n=3), y=Counter(n=1))
    v = visual_demand(dict(records=rows), service, layers, allowed, None)
    assert v["merged"] == 1 and v["unknown"] == 1 and v["upper_rate"] == 0.5
    assert v["categories"]["sample"]["attributes"]["b"]["rate"] == 1 / 3
    sample = dict(
        layers=layers, slow=2, good=3,
        requests=dict(types={}, gpu_busy_seconds={"9B": 3, "4B": 2}, overlap=2),
    )
    load = demand(sample, {"x": 9, "y": 1}, visual=1, rate=2)
    assert load["p"]["V"] == load["extra_v"] == 0.4
    assert load["b"] == 2.4 and load["d9"] == 0.2
    assert demand(sample, {"x": 9}, visual=None, rate=None)["b"] is None
    layers["x"]["V_reserved"] = 0
    assert demand(sample, {"x": 9}, visual=1, rate=2)["b"] == 2


def test_exhaustion_requires_same_input_and_matching_debt(tmp_path):
    item = dict(id="x", reason="failed", input_digest="a")
    finish = dict(failed=[dict(id="x")], debt=dict(n=1, items=[item]))
    failure = dict(inputDigest="a", errorType="truncation")

    def pending(rounds, last):
        calls = {"x": [failure, failure, last]}
        return exhausted_failures(tmp_path, finish, {"x": rounds}, calls)["pending"]

    assert not pending({1, 2}, failure)
    assert pending({1}, failure)
    assert pending({1, 2}, dict(failure, inputDigest="b"))
    for change in (dict(id="y"), dict(reason="unknown_uncommitted"), dict(input_digest="b")):
        finish["debt"]["items"] = [dict(item, **change)]
        assert pending({1, 2}, failure)
    del finish["debt"]["items"]
    assert pending({1, 2}, failure)
    finish["manual"] = [dict(recordId="x", inputDigest="a", failureCount=3, lastError="truncation")]
    finish["debt"]["items"] = [dict(item, reason="difference"), item]
    assert not pending(set(), failure)
    assert pending({1, 2}, dict(failure, inputDigest="b"))
    finish["manual"] = []
    assert pending({1, 2}, failure)


def test_recorded_a100_counts_once_and_spec_is_conditional():
    card = dict(id="one", type="A100", service="log", start=1, end=3601, exclusive=True, price=2)
    sessions = [dict(id="a", ready=10, **{"9B": card, "4B": card})]
    second = dict(card, start=4001, end=7601)
    sessions.append(dict(id="b", ready=4010, **{"9B": second, "4B": second}))
    spans = [dict(session=s["id"], start=s["ready"], end=s["ready"] + 10) for s in sessions]
    errors = []
    calendar = pair_calendar(dict(sessions=sessions), dict(stock=dict(spans=spans)), errors)
    assert not errors and calendar["topology"] == "shared_a100"
    assert calendar["hours"] == {"one": 2} and calendar["total_charge"] == 4
    check_budget()


def test_freeze_pk_ranges_match_original_plan(tmp_path, monkeypatch):
    ids = [f"rec_{i:012x}" for i in range(8193)]
    ds = source.DATASETS[0]
    binding = dict(
        datasetName=ds,
        fieldContracts={"mixedSourceCategories": ["饰品"]},
        textFields=["title", "extras"],
        imageFields=["photos"],
    )
    rows = [
        dict(
            id=ids[i],
            dataset_name=ds,
            emitted_at="2026-01-01T00:00:00Z",
            record_index=i,
            payload_json=json.dumps(
                dict(title=str(i), photos=["https://fixture/image.jpg"], parent_category_name="饰品", extras=[1, 2])
            ),
        )
        for i in (0, 2, 4095, 8192)
    ]
    slices = []

    class Database:
        def close(self):
            pass

        @contextmanager
        def cursor(self):
            yield self

        def execute(self, sql, params):
            low, high, *self.group = params
            assert (low, high) == (self.group[0], self.group[-1])
            assert sql.startswith("SELECT id, dataset_name, payload_json, emitted_at, record_index ")
            assert "FORCE INDEX (PRIMARY) WHERE id >= %s AND id <= %s AND BINARY id IN (" in sql
            assert sql.count("%s") == len(params) and sql.endswith("ORDER BY id")
            slices.append(self.group)

        def fetchall(self):
            return [r for r in rows if r["id"] in self.group]

    monkeypatch.setattr(source.time, "time", lambda: 42)
    monkeypatch.setattr(source, "mysql", Database)
    args = (tmp_path, ids, dict(bindings=[binding]), dict(stock=3, daily=2, visual=4, scan=0), {})
    source.freeze(*args)
    assert [len(group) for group in slices] == [4096, 4096, 1]
    assert [rid for group in slices for rid in group] == ids
    digest = source.sha(tmp_path / "plan.json")
    monkeypatch.setattr(source, "metadata_rows", lambda ids, fixture: iter(rows))
    source.freeze(*args)
    assert source.sha(tmp_path / "plan.json") == digest


def test_visual_request_uses_profile_observation_enums():
    bundle = load_v4_bundle_from_dir(lexicon_dir=LEX)
    branch = next(b for b in bundle["branches"] if b["name"] == "腕表")
    attrs = [a for a in branch["attributes"] if a.get("imagePolicy") == "on_missing"]
    _, response = build_visual_request(attrs, 96)
    schema = response["json_schema"]["schema"]
    assert set(schema["required"]) == {"dial_color", "dial_shape", "strap_material"}
    for attr in attrs:
        config = attr["imageConfig"]
        field = config["valueField"]
        slot = schema["properties"][attr["code"]]
        assert field in slot["required"]
        assert slot["properties"][field] == config["visualSchema"]["properties"][field]


@pytest.mark.parametrize("upper", [False, True])
async def test_merged_visual_request_is_strict(upper):
    attrs = probe_slots(upper)
    slots = {
        a["code"]: dict(
            observation="主物",
            bbox=[0, 0, 900, 900],
            visible=True,
            confused=False,
            value=a["imageConfig"]["visualSchema"]["properties"]["value"]["enum"][0],
        )
        for a in attrs
    }
    slots["outline"]["confused"] = True
    slots["joint_hue"]["bbox"] = [0, 0, 20, 30]
    valid = json.dumps(slots)
    contents = iter([valid, "```json\n" + valid + "\n```", "{}", json.dumps(dict(slots, extra=1))])
    limit = 1536 if upper else 512
    image = SimpleNamespace(dataUrl="data:image/jpeg;base64,YWJj", processedSize=(448, 448))
    sent = []

    def respond(request):
        body = json.loads(request.content)
        assert body["model"] == MODELS["9B"]
        assert body["max_completion_tokens"] == limit
        schema = body["response_format"]["json_schema"]
        assert schema["strict"] and schema["name"] == "v4_visual_joint_extraction"
        assert schema["schema"]["required"] == list(slots)
        assert body["messages"][-1]["content"][0]["image_url"]["url"] == image.dataUrl
        choice = dict(message=dict(content=next(contents)), finish_reason="stop")
        return httpx.Response(200, json=dict(choices=[choice]))

    model = dict(DEFAULT_MODEL_SETTINGS["defaultModel"], model=MODELS["9B"], baseUrl="http://fixture/v1")
    client = ModelClient(dict(DEFAULT_MODEL_SETTINGS, defaultModel=model), transport=httpx.MockTransport(respond))

    async def send():
        return await extract_visual(
            client, image, attrs, dict(minTargetBoxShortEdgePx=96), max_tokens=limit, before_send=sent.append
        )

    try:
        assert await send() == dict(body_hue="红", outline=None, joint_hue=None)
        for error in (ModelJsonParseError, ModelSchemaError, ModelSchemaError):
            with pytest.raises(error) as failed:
                await send()
            assert failed.value.status_code == 200
        assert len(sent) == 4 and len(set(sent)) == 1
    finally:
        await client.aclose()
    with pytest.raises(ValueError):
        build_visual_request([dict(attrs[0], parseConfig={"textOnly": True})], 96)


def test_retry_time_includes_old_trial_and_excludes_pause_from_active(tmp_path):
    rows = []

    def log(clock, event, **fields):
        rows.append(dict(t=clock, m=clock, event=event, **fields))

    def start(clock):
        log(clock, "open", session="test", primary="p", secondary="s", concurrency=4, free=1000)
        log(clock, "begin", db=10)

    def commit(clock, outcome):
        stats = dict(outcomes=[outcome], ledgerCommitWallMs=1, groupingCpuMs=1)
        log(clock, "commit", ids=["a"], kind="manifest", stats=stats)

    def finish(clock, failed):
        log(clock, "finish", total=1, failed=failed, debt=dict(n=len(failed)), db=11, bundle=5)

    start(1)
    commit(3, "failed")
    log(4, "retry", ids=["a"])
    commit(7, "failed")
    log(8, "end")
    finish(9, [{"id": "a"}])
    start(100)
    log(101, "retry", ids=["a"], round=2)
    commit(105, "ok")
    log(106, "retry_end", round=2)
    finish(107, [])
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    stage = summarize(tmp_path, dict(records=[dict(id="a", layer="sample")]))
    assert stage["retries"] == dict(rounds={1: 1, 2: 1}, unique=1, recovered=1, failed=0, active=9)
    assert stage["waits"]["detected_to_commit"]["max"] == 102
    assert stage["per_item"] == stage["active"] == 15
    assert stage["counts"]["failed"] == 2 and stage["good"] == 1


@pytest.mark.parametrize("name", ["stock", "visual"])
def test_repair_reuses_sealed_parent_once(tmp_path, name):
    args = SimpleNamespace(work_dir=tmp_path, record_db="events.db", revision="new")
    base = tmp_path / name / "0001"
    base.mkdir(parents=True)
    row = dict(id="a")
    with closing(ReplayBundle.open_for_record(base / args.record_db)) as bundle:
        with bundle.record_scope("a", input_record=row):
            pass
        bundle.seal_manifest(expected_record_ids=["a"], extra=dict(partial=False))
    events = base / "events.jsonl"
    events.write_text(json.dumps(dict(event="finish", failed=[row])) + "\n")
    source.save(base / "retry.json", [row])
    source.save(base / "done.json", dict(concurrency=16, events_sha256=source.sha(events)))
    plan = dict(records=[row])
    trial = repair_directory(args, name, plan)
    assert trial.name == "0002" and not (trial / "done.json").exists()
    assert (trial / args.record_db).exists() == (name == "stock")
    assert (trial / "retry.json").exists() == (name == "stock")
    assert repair_directory(args, name, plan) == trial
    assert source.sha(events) == source.read(base / "done.json")["events_sha256"]
    args.revision = "changed"
    with pytest.raises(ValueError, match="same revision"):
        repair_directory(args, name, plan)


def test_recording_requires_exact_v2_allowlist(tmp_path, monkeypatch):
    path = tmp_path / "allowed_ids_v2.json"
    monkeypatch.setattr(source, "ALLOWED_PATH", path)
    monkeypatch.setattr(source, "ALLOWED_COUNT", 2)
    with pytest.raises(ValueError, match="requires"):
        source.allowed(tmp_path / "v1.json")
    source.save(path, {"record_ids": ["b", "b"]})
    monkeypatch.setattr(source, "ALLOWED_SHA", source.sha(path))
    with pytest.raises(ValueError, match="manifest"):
        source.allowed(path)
    source.save(path, {"record_ids": ["b", "a"]})
    with pytest.raises(ValueError, match="SHA-256"):
        source.allowed(path)
    monkeypatch.setattr(source, "ALLOWED_SHA", source.sha(path))
    assert source.allowed(path) == ["a", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exhaust", [False, True])
async def test_isolated_9b_redo_from_legacy_recording(tmp_path, monkeypatch, exhaust):
    from product_intel import v4_attempts
    from scripts.m3_capacity import driver, redo, smoke
    from test_product_intel_v4_m2_phase_c import _build_synthetic_bundle
    from test_product_intel_v4_m3 import DS, populate
    from test_product_intel_v4_scheduler import item, setup, snapshot

    svc, pid = setup(tmp_path)
    monkeypatch.setattr(driver, "RELEASE", svc.v4.context(pid)[1].release_digest)
    monkeypatch.setattr(driver, "DATASETS", (DS,))
    local = svc.desktop_store
    populate(local, 7)
    with closing(local._connect()) as db, db:
        for i in range(7):
            db.execute("UPDATE emitted_records SET payload_json=? WHERE id=?", (json.dumps(item(i)), f"i{i:04}"))
    await svc.close()
    svc.store.close()
    old = tmp_path / "original"
    old.mkdir()
    out = tmp_path / "isolated"
    out.mkdir()
    args = SimpleNamespace(original=old, work_dir=out, profile_json=old / "profile.json", verify=False,
                           m2_release=tmp_path / "release.json", fixture=tmp_path / "source", session="fixture",
                           record_db="events.db", revision="synthetic", secondary_url="http://offline.invalid/v1")
    source.save(args.profile_json, _build_synthetic_bundle(tmp_path / "synth_lex"))
    source.save(args.m2_release, snapshot(tmp_path, "base"))
    ids = [f"i{i:04}" for i in range(7)]
    manifest = tmp_path / "allowed_ids_v2.json"
    source.save(manifest, dict(record_ids=ids[:6]))
    monkeypatch.setattr(source, "ALLOWED_PATH", manifest)
    monkeypatch.setattr(source, "ALLOWED_COUNT", 6)
    monkeypatch.setattr(source, "ALLOWED_SHA", source.sha(manifest))
    original_response = smoke.generate_mock_chat_response
    requests = []

    def respond(body):
        requests.append(body)
        result = original_response(body)
        text = body["messages"][-1]["content"]
        if item(6)["title"] not in text and ("frequency_penalty" not in body or
                (item(0)["title"] in text and (exhaust or body["frequency_penalty"] == .25))):
            result["choices"][0].update(finish_reason="length", message=dict(content='{"x":' + "\n" * 43000))
            result["usage"]["completion_tokens"] = 1536
        return result

    monkeypatch.setattr(smoke, "generate_mock_chat_response", respond)
    with smoke.endpoint([]) as model, monkeypatch.context() as legacy:
        legacy.setattr(v4_attempts, "WHITESPACE_PENALTY", {1: None, 2: None})
        args.primary_url = args.secondary_url = model + "/v1"
        for name, group in [("stock", ids[:5] + [ids[6]]), ("insert", [ids[5]])]:
            folder = old / name / "0002"
            folder.mkdir(parents=True)
            plan = dict(records=[dict(id=rid, ds=DS) for rid in group], order_sha256=source.ids_hash(group))
            await driver.Segment("stock", plan, folder, args, ids, 4).run()
            source.save(folder / "done.json", dict(concurrency=4, events_sha256=source.sha(folder / "events.jsonl")))
    assert len(requests) == 19
    before = {p: source.sha(p) for p in old.rglob("*") if p.is_file()}
    requests.clear()
    args.secondary_url = "http://offline.invalid/v1"
    with closing(local._connect()) as db, db:
        db.execute("""UPDATE emitted_records SET cache_refs_json='[{"key":"new"}]'""")
    monkeypatch.setattr(source, "LimitedSource", lambda group, log: local)
    with smoke.endpoint([503]) as model, pytest.raises(SystemExit) as pause:
        args.primary_url = model + "/v1"
        await redo.execute(args)
    assert pause.value.code == 75
    with smoke.endpoint([]) as model:
        args.primary_url = model + "/v1"
        if exhaust:
            with pytest.raises(SystemExit) as failed:
                await redo.execute(args)
            assert failed.value.code == 1
        else:
            await redo.execute(args)
    report = source.read(out / "redo.json")
    assert all(r["model"] == MODELS["9B"] and r["frequency_penalty"] in (.25, .5) for r in requests)
    assert len(requests) >= 7 and any(r["frequency_penalty"] == .5 for r in requests)
    assert sum(s["good"] for s in report["stages"].values()) == 6 - int(exhaust)
    if exhaust:
        stock = report["stages"]["stock"]
        assert stock["manual"][0]["failureCount"] == 3 and stock["debt"]["n"] == 1
        assert stock["failed"] == [dict(id=ids[0])]
        assert stock["items"][ids[0]]["final_commit"] is None
        assert len(stock["items"][ids[0]]["retries"]) == 2
        return
    for stage in report["stages"].values():
        assert stage["a10"]["status"] == "pass" and not stage["manual"] and not stage["failed"]
        for row in stage["items"].values():
            assert row["final_commit"] and row["original_to_success_s"] >= row["redo_to_success_s"] > 0
            assert all(f["legacy"] != f["with_cache_refs"] for f in row["original"])
    args.verify = True
    monkeypatch.setattr(source, "LimitedSource", None)
    await redo.execute(args)
    assert source.read(out / "redo.json") == report
    assert before == {p: source.sha(p) for p in old.rglob("*") if p.is_file()}
