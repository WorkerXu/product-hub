"""M3 capacity regressions with fictional inputs and no external services."""

import json
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from types import SimpleNamespace

import httpx
import pytest

from product_intel.model_client import ModelClient, ModelJsonParseError, ModelSchemaError
from product_intel.replay_bundle import ReplayBundle
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.v4_profile import load_v4_bundle_from_dir
from product_intel.v4_visual import build_visual_request, extract_visual
from scripts.m3_capacity import source
from scripts.m3_capacity.__main__ import repair_directory
from scripts.m3_capacity.bill import demand, pair_calendar, summarize
from scripts.m3_capacity.driver import MODELS
from scripts.m3_capacity.evidence import exhausted_failures, visual_demand, visual_slots
from scripts.m3_capacity.smoke import check_budget
from scripts.m3_capacity.visual import probe_slots
from scripts.verify_m3_cold import LEX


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
