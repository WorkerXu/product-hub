"""M4 stage 2. Fictional listings and in-process transports, including the image source."""

import asyncio
import base64
from hashlib import sha256
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
import httpx
from PIL import Image, ImageFilter, ImageStat
import pytest

from backend.product_intel_routes import create_product_intel_router
from product_intel import image_prep
from product_intel.mock_model import MockModelTransport, generate_mock_chat_response
from product_intel.model_client import ModelClient, ModelClientError
from product_intel.offline_eval import run_offline_eval_v4
from product_intel.replay_bundle import ReplayBundle
from product_intel.replay_errors import ReplayInputConflictError, ReplayIntegrityError
from product_intel.service import ProductIntelService
from product_intel.v4_dispatch import ItemClient
from product_intel.v4_engine import (
    _extract_single_v4_m1, finalize_and_persist_v4_chunk, run_batch_v4, run_single_v4, v4_input,
)
from product_intel.v4_export import result_to_prediction_record
from product_intel.v4_fault_injection import V4FaultController, V4FaultEntry, V4FaultPlan, FaultInjectingTransport
from product_intel.v4_grouping import restore_m1_base_attributes
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_profile import (
    V4_VISUAL_PROFILE_DIR, compile_v4_bundle, import_v4_bundle_to_store, load_v4_bundle_from_dir,
)
from product_intel.v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B
from product_intel.v4_visual_completion import SCHEMA_NAME

SETTINGS = dict(
    engineMode="v4",
    defaultModel=dict(baseUrl="http://local.invalid/v1", model=DEFAULT_MODEL_9B),
    advancedModel=dict(enabled=True, baseUrl="http://local.invalid/v1", model=DEFAULT_MODEL_4B, enableThinking=False),
)
URL = "https://synthetic.invalid/first"
OTHER = "https://synthetic.invalid/other"


@pytest.fixture(scope="module")
def profile():
    return compile_v4_bundle(load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))


@pytest.fixture(scope="module")
def release(profile):
    return compile_m2_release(dict(releaseId="test"), profile=profile)


def png(size=(400, 300), *, color="white", orientation=1):
    picture = Image.new("RGBA", size, color)
    if size[1] > 10000:
        # A two-pixel-wide thumbnail needs a visible edge along its long axis.
        picture.paste("black", (0, size[1] // 2, size[0], size[1]))
    exif = picture.getexif()
    exif[274] = orientation
    buf = BytesIO()
    picture.save(buf, "PNG", exif=exif)
    return buf.getvalue()


def listing(category="箱包", **fields):
    return dict(recordId="invented", sourceDataset="std_sku_products", images=[URL, OTHER],
                item=dict(category_name=category, title="云星", image_url=OTHER) | fields)


def schema(body):
    return body["response_format"]["json_schema"]


def mutate(override):
    def handler(body, _):
        if schema(body)["name"] != SCHEMA_NAME:
            return None
        payload = generate_mock_chat_response(body)
        message = payload["choices"][0]["message"]
        answer = json.loads(message["content"])
        change = override(answer)
        message["content"] = change if isinstance(change, str) else json.dumps(answer, ensure_ascii=False)
        return httpx.Response(200, json=payload)
    return handler


async def trial(profile, release, *, record=None, edit=None, image=None, **options):
    transport = MockModelTransport(fault_injector=mutate(edit) if edit else None)
    client = ModelClient(SETTINGS, transport=transport)
    requested = []

    def serve(req):
        requested.append(str(req.url))
        if isinstance(image, Exception):
            raise image
        if isinstance(image, httpx.Response):
            return image
        return httpx.Response(200, content=png() if image is None else image)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as images:
        result = await run_single_v4(
            compiled=profile, m2_release=release, model_client=client, record=record or listing(),
            http_client=images, **options,
        )
    assert requested in ([], [URL])
    return result, transport.requests, requested


def sent_image(body):
    messages = body["messages"]
    url = messages[-1]["content"][0]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    return base64.b64decode(url.split(",")[1])


async def test_all_cells_protocol_and_grouping(profile, release):
    cells = positives = abstentions = 0
    for category, slots in profile.visual_contract.branches.items():
        if not slots:
            continue
        rec = listing(category)
        with patch.object(image_prep, "decode_rgb_image", wraps=image_prep.decode_rgb_image) as decode:
            result, bodies, requested = await trial(profile, release, record=rec)
        assert decode.call_count == 1 and requested == [URL]
        assert result["calls"] == dict(calls4b=1, calls4bText=0, calls4bImage=1, calls9bText=1, calls9bVisual=1)
        route, text, visual = bodies
        assert sent_image(route) == sent_image(visual)
        assert isinstance(text["messages"][-1]["content"], str)
        assert [body["max_completion_tokens"] for body in bodies] == [220, 1536, 1536]
        assert [body["model"] for body in bodies] == [DEFAULT_MODEL_4B, DEFAULT_MODEL_9B, DEFAULT_MODEL_9B]
        for body in bodies:
            assert body["temperature"] == 0 and not body["chat_template_kwargs"]["enable_thinking"]
        spec = schema(visual)
        assert spec["name"] == SCHEMA_NAME and spec["strict"]
        assert spec["schema"]["required"] == ["subject", *(s.code for s in slots)]
        assert spec["schema"]["additionalProperties"] is False
        assert len(visual["messages"][-1]["content"]) == 2
        for secret in ("云星", "invented", URL, OTHER):
            assert secret not in json.dumps(visual, ensure_ascii=False)
        plan = result["trace"]["visual"]
        assert len(plan["requestHash"]) == 64
        assert plan["image"]["firstUse"] == "route" and plan["image"]["reused"]
        assert plan["image"]["processedSha256"] == sha256(sent_image(visual)).hexdigest()
        assert plan["image"]["rawSha256"] == sha256(png()).hexdigest()
        assert URL not in json.dumps(plan) and "base64" not in json.dumps(plan)
        restored = restore_m1_base_attributes(result["attributes"])
        pred = result_to_prediction_record(result)
        for slot in slots:
            code = slot.code
            cell = spec["schema"]["properties"][code]
            assert cell["additionalProperties"] is False and cell["required"] == list(cell["properties"])
            assert set(cell["properties"][slot.value_field]["enum"]) == {*slot.concepts, *slot.abstain_tokens}
            assert plan["slots"][code]["applied"]
            attr = result["attributes"][code]
            assert restored[code]["status"] == "missing" and attr["source"] == "image"
            assert not attr.get("m2RuleFilled") and attr["span"] == attr["sourceField"] == ""
            assert attr["value"] == attr["rawValue"] == pred["attributes"][code]
            assert attr["conceptId"] == slot.concepts[attr["value"]]
            assert result["groups"][code]["groupCode"] == pred["groups"][code]
            cells += 1
            positives += len(slot.concepts)
            abstentions += len(slot.abstain_tokens)

        # Exercise every positive mapping and every abstention on the actual V wire.
        variants = {s.code: [*s.concepts, *s.abstain_tokens] for s in slots}
        for index in range(max(map(len, variants.values()))):
            def choose(answer):
                for s in slots:
                    choices = variants[s.code]
                    value = choices[index % len(choices)]
                    cue = next((cue for cue, v in s.observations.items() if v == value), "unknown")
                    answer[s.code].update(observation=cue, **{s.value_field: value})

            item, _, _ = await trial(profile, release, record=rec, edit=choose)
            for slot in slots:
                values = variants[slot.code]
                value = values[index % len(values)]
                attr = item["attributes"][slot.code]
                if value in slot.concepts:
                    assert attr["value"] == value and attr["conceptId"] == slot.concepts[value]
                    assert item["groups"][slot.code]["rawAlias"] == value
                else:
                    assert attr["status"] == "missing" and slot.code not in item["groups"]

        def contradict(answer):
            for s in slots:
                row = answer[s.code]
                row["observation"] = next(
                    cue for cue, v in s.observations.items() if cue != "unknown" and v != row[s.value_field]
                )
        rejected, _, _ = await trial(profile, release, record=rec, edit=contradict)
        assert rejected["status"] == "ok"
        for s in slots:
            assert rejected["trace"]["visual"]["slots"][s.code]["visualReason"] in ("negative_rule", "observation_conflict")
            assert s.code not in rejected["groups"]
    assert (cells, positives, abstentions) == (15, 165, 16)


@pytest.mark.parametrize("change,reason", [
    (dict(part="other"), "wrong_part"), (dict(part="unknown"), "wrong_part"), (dict(bbox=None), "no_box"),
    (dict(visible=False), "not_visible"), (dict(confused=True), "confused"),
    (dict(risk="反光"), "risk"), (dict(risk="unknown"), "risk"), (dict(observation="unknown"), "unknown_observation"),
    (dict(primaryColor="不确定"), "abstain_token"), (dict(primaryColor="红色"), "observation_conflict"),
    (dict(bbox=[0, 0, 239, 320]), "box_too_small"), (dict(bbox=[0, 0, 240, 319]), "box_too_small"),
])
async def test_independent_rejection(profile, release, change, reason):
    result, _, _ = await trial(profile, release, edit=lambda a: a["color"].update(change))
    assert result["status"] == "ok"
    assert result["trace"]["visual"]["slots"]["color"]["visualReason"] == reason
    assert result["attributes"]["color"]["status"] == "missing"
    assert result["attributes"]["hardware_color"]["source"] == result["attributes"]["bag_style"]["source"] == "image"


@pytest.mark.parametrize("subject", ["ambiguous", "unclear", "mismatch"])
async def test_subject_abstains_without_reroute(profile, release, subject):
    result, _, _ = await trial(profile, release, edit=lambda a: a.update(subject=subject))
    assert result["status"] == "ok" and result["category"] == "箱包" and result["calls"]["calls4b"] == 1
    assert all(x["visualReason"] == f"subject_{subject}" for x in result["trace"]["visual"]["slots"].values())
    assert not result["groups"]


@pytest.mark.parametrize("edit", [
    lambda a: json.dumps(a).replace('"subject":', '"subject":"unique","subject":'),
    lambda a: json.dumps(a).replace('"visible":', '"visible":false,"visible":', 1),
    lambda a: a.update(brand={}), lambda a: a.pop("color"), lambda a: a.update(subject="other"),
    lambda a: a["color"].update(confused=1), lambda a: a["color"].update(visible="true"),
    lambda a: a["color"].update(part="hardware"), lambda a: a["color"].update(risk="perfect"),
    lambda a: a["color"].update(observation=""), lambda a: a["color"].update(primaryColor="越界"),
    lambda a: a["color"].update(hardwareColor="黑色"), lambda a: a["color"].pop("bbox"),
    *[lambda a, box=box: a["color"].update(bbox=box) for box in (
        [0, 0, 5], [0, 0, 5, 5, 5], [False, 0, 1000, 1000], [0.0, 0, 1000, 1000],
        [-1, 0, 5, 5], [0, 0, 5, 1001], [1, 0, 1, 5], [0, 5, 5, 5], [0, 6, 5, 5],
        [6, 0, 5, 5], [0, 0, float("nan"), 5], "1234",
    )],
])
async def test_protocol_failure_rejects_entire_record(profile, release, edit):
    result, bodies, _ = await trial(profile, release, edit=edit)
    assert len(bodies) == 3 and result["calls"]["calls9bVisual"] == 1
    assert result["status"] == "failed" and result["failedStep"] == "visual"
    assert result["errorType"] == "schema_error" and result["trace"]["httpStatus"] == 200
    assert result["trace"]["visual"]["eligibleCodes"] and result["trace"]["visual"]["requestHash"]
    assert not result["attributes"] and not result["groups"]
    assert result_to_prediction_record(result)["category"] == "FAILED"


@pytest.mark.parametrize("size,orientation,processed,box,accepted", [
    ((400, 300), 1, [400, 300], [0, 0, 240, 320], True),
    ((400, 300), 6, [300, 400], [0, 0, 240, 320], False),
    ((400, 300), 6, [300, 400], [0, 0, 320, 240], True),
    ((1600, 1200), 1, [517, 387], [100, 200, 400, 420], False),
    ((100, 100), 1, [100, 100], [40, 40, 1000, 1000], True),
    ((100, 12000), 1, [40, 4907], [0, 0, 1000, 1000], False),
])
async def test_pixels(profile, release, size, orientation, processed, box, accepted):
    image = png(size, color=(0, 0, 0, 0), orientation=orientation)
    result, bodies, _ = await trial(profile, release, image=image, edit=lambda a: a["color"].update(bbox=box))
    plan = result["trace"]["visual"]
    original = image_prep.decode_rgb_image(image)
    assert plan["image"]["originalSize"] == list(original.size)
    assert plan["image"]["processedSize"] == processed
    assert plan["slots"]["color"]["accepted"] is accepted
    with Image.open(BytesIO(sent_image(bodies[-1]))) as jpeg:
        assert list(jpeg.size) == processed and jpeg.getpixel((0, 0)) == (255, 255, 255)
    thumb = original.convert("L")
    thumb.thumbnail((256, 256), Image.Resampling.BILINEAR)
    expected = round(ImageStat.Stat(thumb.filter(ImageFilter.FIND_EDGES)).var[0], 2)
    assert plan["image"]["sharpness"] == expected
    assert image_prep.compute_sharpness_score(original, 27) != expected


async def test_quality_and_gate_boundaries(profile, release):
    for source, reason, r_image in [
        (png((99, 100)), "size_gate_skipped", 0),
        (png(color="black"), "low_sharpness", 1),
    ]:
        result, bodies, requested = await trial(profile, release, image=source)
        assert result["status"] == "ok" and len(bodies) == 2 and requested == [URL]
        assert result["calls"]["calls4bImage"] == r_image and result["calls"]["calls9bVisual"] == 0
        assert result["trace"]["visual"]["stage"] == reason
    for score, calls in [(9.99, 0), (10, 1)]:
        with patch.object(image_prep, "compute_sharpness_score", return_value=score) as compute:
            result, _, _ = await trial(profile, release)
        assert result["calls"]["calls9bVisual"] == calls
        assert compute.call_count == 1 and compute.call_args.args[1] == 256


@pytest.mark.parametrize("routing", [False, True])
@pytest.mark.parametrize("source,status", [
    (b"", "download_empty"), (b"invented", "decode_error"), (httpx.ReadTimeout("test"), "download_timeout"),
    (httpx.Response(503), "download_http_error"), (httpx.ConnectError("test"), "download_transport_error"),
])
async def test_first_image_faults(profile, release, routing, source, status):
    item, bodies, reqs = await trial(profile, release, image=source, allow_visual_routing=routing,
                                    allow_visual_completion=True)
    assert item["status"] == "failed" and item["failedStep"] == "image_fetch" and reqs == [URL]
    assert item["trace"]["visual"]["image"]["status"] == status
    assert item["calls"]["calls9bVisual"] == 0 and len(bodies) == (0 if routing else 2)
    assert item["calls"]["calls4bImage"] == 0


async def test_disabled_routing_global_switch_and_legacy(profile, release):
    old = compile_v4_bundle(load_v4_bundle_from_dir())
    for compiled, active in ((old, None), (profile, release)):
        for global_on, route, allow_v, count_r, count_v in [
            (False, True, True, 0, 0), (False, False, True, 0, 0), (True, True, False, 1, 0),
            (True, False, None, 0, 0), (True, False, True, 0, int(compiled is profile)),
        ]:
            item, _, reqs = await trial(compiled, active, use_images=global_on, allow_visual_routing=route,
                                        allow_visual_completion=allow_v)
            assert item["calls"]["calls4bImage"] == count_r and item["calls"]["calls9bVisual"] == count_v
            assert len(reqs) == int(bool(count_r or count_v))
        disabled = v4_input(dict(id="dry", datasetName="std_sku_products", payload=listing()["item"]),
                            compiled.bindings_by_dataset["std_sku_products"], use_images=False)
        item, _, reqs = await trial(compiled, active, record=disabled, allow_visual_completion=True)
        assert not reqs and item["calls"]["calls4bText"] == 1 and item["calls"]["calls9bVisual"] == 0

    no_image = listing()
    no_image["images"] = []
    del no_image["item"]["image_url"]
    val, _, reqs = await trial(profile, release, record=no_image)
    assert not reqs and val["trace"]["visual"]["stage"] == "no_image"
    for record in [listing(title="双肩包", properties_map={"颜色": "黑色", "五金颜色": "无金属"}),
                   listing(title="座钟")]:
        item, _, reqs = await trial(profile, release, record=record)
        assert not reqs and not item["calls"]["calls9bVisual"]


async def test_alias_priority_and_reprojection(profile, release):
    rules = [dict(ruleId="blue", attrCode="color", surface="云星", targetConceptId="color_blue")]
    approved = compile_m2_release(dict(releaseId="other", approvedRules=rules), profile=profile)
    result, bodies, _ = await trial(profile, approved, record=listing(title="云星 双肩包"))
    assert schema(bodies[-1])["schema"]["required"] == ["subject", "hardware_color"]
    assert result["attributes"]["color"]["value"] == "蓝色"
    assert result["attributes"]["color"]["m2RuleFilled"]
    assert result["trace"]["visual"]["slots"]["color"]["reason"] == "approved_alias"
    blocked, bodies, _ = await trial(profile, release, record=listing(properties_map={"颜色": "星云丝影"}))
    assert "color" not in schema(bodies[-1])["schema"]["required"]
    assert blocked["attributes"]["color"]["status"] == "missing"
    assert not blocked["trace"]["visual"]["slots"]["color"]["eligible"]
    client = ModelClient(SETTINGS, transport=MockModelTransport())
    entry = await _extract_single_v4_m1(compiled=profile, planning_release=release, record=listing(), model_client=client)

    def project(snapshot):
        items, _ = finalize_and_persist_v4_chunk(compiled=profile, extracted_entries=[entry], m2_release=snapshot)
        return items[0]

    base = project(release)
    assert base["attributes"]["color"]["source"] == "image"
    assert project(approved)["trace"]["visual"]["slots"]["color"]["projectionReason"] == "approved_alias"
    assert project(release) == base
    assert "applied" not in entry["result"]["trace"]["visual"]["slots"]["color"]
    assert entry["result"]["attributes"]["color"]["status"] == "missing"
    entry["result"]["trace"]["visual"]["slots"]["color"]["answer"]["risk"] = "unknown"
    with pytest.raises(ValueError, match="Inconsistent visual evidence"):
        project(release)


@pytest.mark.parametrize("fault", [
    "timeout", "http_400", "http_500", "http_503", "truncation", "empty_response", "bad_json", "schema_reject",
])
async def test_step_specific_faults(profile, release, fault):
    controller = V4FaultController(V4FaultPlan([V4FaultEntry("invented", fault, target_stage="visual")]))
    transport = FaultInjectingTransport(MockModelTransport(), controller)
    client = ModelClient(SETTINGS, transport=transport)
    batch = await run_batch_v4(
        compiled=profile, records=[listing()], model_client=client, m2_release=release,
        image_transport=httpx.MockTransport(lambda _: httpx.Response(200, content=png())),
        fault_controller=controller,
    )
    assert controller.was_fired("invented")
    result = batch["items"][0]
    assert result["failedStep"] == "visual" and result["status"] == "failed"
    assert batch["callStats"]["calls9bTotal"] == 2 and batch["callStats"]["calls4bImage"] == 1
    assert result["trace"]["visual"]["requestHash"] and result["trace"]["visualLatencyMs"] >= 0
    assert result_to_prediction_record(result)["groups"] == {}


async def test_dispatch_validation_and_redo_isolation(profile, release):
    def invalid(answer):
        answer["color"]["bbox"] = [1, 1, 1, 2]

    pool = SimpleNamespace(service=SimpleNamespace(store=None), image_slots=asyncio.Semaphore(1),
                           gate=asyncio.Event(), outage=None, generation=0)
    pool.gate.set()
    prior = dict(inputDigest="x", failureCount=1, whitespaceRun=128, references={"text_extract": "t", "visual": "v"})
    position = SimpleNamespace(input_digest="x", prior_failure=prior)
    for outcome in ("invalid", "whitespace", "ok"):
        def send(body, index):
            if schema(body)["name"] != SCHEMA_NAME:
                return None
            if outcome == "invalid":
                return mutate(invalid)(body, index)
            if outcome == "whitespace":
                return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": " " * 129}}]})

        mock = MockModelTransport(fault_injector=send)
        client = ItemClient(pool, ModelClient(SETTINGS, transport=mock), True, position, 0)
        receipts = []
        client.register = lambda step, *_: step
        client.finish = lambda step, tier, **kwargs: receipts.append((step, kwargs))
        async with httpx.AsyncClient(transport=mock) as images:
            item = await run_single_v4(compiled=profile, m2_release=release, record=listing(),
                                       model_client=client, http_client=images)
        assert [step for step, _ in receipts] == ["image_fetch", "route", "text_extract", "visual"]
        assert mock.requests[1]["frequency_penalty"] == .25 and "frequency_penalty" not in mock.requests[2]
        receipt = receipts[-1][1]
        assert receipt["code"] == 200
        if outcome == "ok":
            assert item["status"] == "ok" and "error" not in receipt
        else:
            assert item["status"] == "failed" and receipt["error"] == item["errorType"]
            assert receipt["whitespace_run"] == 0

    # A dispatch rejected before the send callback must not count as a submitted request.
    mock = MockModelTransport()
    client = ItemClient(pool, ModelClient(SETTINGS, transport=mock), None, None, 0)

    def reject(step, *_):
        if step == "visual":
            raise ModelClientError("no request")

    client.register = reject
    async with httpx.AsyncClient(transport=mock) as images:
        item = await run_single_v4(compiled=profile, m2_release=release, record=listing(),
                                   model_client=client, http_client=images)
    assert item["status"] == "failed" and item["calls"]["calls9bVisual"] == 0
    assert len(mock.requests) == 2 and "requestHash" not in item["trace"]["visual"]


async def test_concurrent_trials_and_delays(profile, release):
    active = peak = 0

    async def delayed(request):
        nonlocal active, peak
        assert request.method == "POST"
        payload = json.loads(request.content)
        if payload["model"] == DEFAULT_MODEL_9B:
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(.01)
            active -= 1
        return httpx.Response(200, json=generate_mock_chat_response(payload))

    requests = []

    def images(req):
        requests.append(req.url)
        return httpx.Response(200, content=png())

    records = [dict(listing(), recordId=str(i)) for i in range(4)]
    batch = await run_batch_v4(
        compiled=profile, records=records, m2_release=release,
        model_client=ModelClient(SETTINGS, transport=httpx.MockTransport(delayed)), concurrency=2,
        image_transport=httpx.MockTransport(images), allow_visual_routing=False, allow_visual_completion=True,
    )
    assert len(requests) == 4 and peak == 2
    assert batch["callStats"]["calls9bTotal"] == 8
    for item in batch["items"]:
        assert item["latencyMs"] >= item["trace"]["visualLatencyMs"] >= 9
        assert item["trace"]["visual"]["image"]["firstUse"] == "visual"
        assert not item["trace"]["visual"]["image"]["reused"]


@pytest.mark.parametrize("routing", [True, False])
async def test_v2_record_replay_and_signature(profile, release, tmp_path, routing):
    image = png(orientation=6)
    digest = sha256(image).hexdigest()
    record = dict(listing(), expectedImageSha256ByIndex={"0": digest})
    bad = dict(record, expectedImageSha256ByIndex={"0": "0" * 64})
    opts = dict(compiled=profile, m2_release=release, allow_visual_routing=routing,
                allow_visual_completion=True, capture_m1_semantic_digest=True)
    source = httpx.MockTransport(lambda req: httpx.Response(200, content=image))
    db = tmp_path / "local"
    recorder = ReplayBundle.open_for_record(db)
    try:
        for bundle in (None, recorder):
            model = ModelClient(SETTINGS, transport=MockModelTransport(), replay_bundle=bundle)
            with pytest.raises(ReplayInputConflictError):
                await run_batch_v4(**opts, model_client=model, records=[bad], image_transport=source)
            batch = await run_batch_v4(**opts, model_client=model, records=[record], image_transport=source)
            if bundle is None:
                off = batch["items"][0]
            else:
                recorded = batch["items"][0]
        recorder.seal_manifest(expected_record_ids=["invented"])
    finally:
        recorder.close()
    reader = ReplayBundle.open_readonly(db)
    try:
        events = reader.get_committed_record_events("invented")
        assert [(e.logical_call, e.event_kind) for e in events] == [
            ("v4.route", "image"), ("v4.route", "llm"), ("v4.text_extract", "llm"),
            *([] if routing else [("v4.visual", "image")]), ("v4.visual", "llm"),
        ]
        audit = recorded["trace"]["visual"]["image"]
        assert events[audit["eventSeq"]].payload["raw_sha256"] == digest
        assert events[-1].payload["image_refs"] and not events[2].payload["image_refs"]
        assert events[-1].payload["request_hash"] == recorded["trace"]["visual"]["requestHash"]
        model = ModelClient(SETTINGS, replay_bundle=reader)
        with patch.object(image_prep, "encode_pil_image", side_effect=AssertionError), \
                patch.object(httpx, "AsyncClient", side_effect=AssertionError):
            replay = await run_batch_v4(**opts, model_client=model, records=[record])
            with pytest.raises(ReplayInputConflictError):
                await run_batch_v4(**opts, model_client=model, records=[bad])
            with pytest.raises(ReplayInputConflictError):
                await run_batch_v4(**opts, model_client=model, records=[dict(record, images=[OTHER])])
            with pytest.raises(ReplayIntegrityError):
                await run_batch_v4(**dict(opts, allow_visual_completion=False), model_client=model, records=[record])
        for item in (off, replay["items"][0]):
            assert item["_m1SemanticDigest"] == recorded["_m1SemanticDigest"]
            assert item["trace"]["visual"] == recorded["trace"]["visual"]
            assert result_to_prediction_record(item) == result_to_prediction_record(recorded)
    finally:
        reader.close()


async def test_offline_trial_record_replay_and_faults(tmp_path, profile, release):
    records = [
        dict(id="trial", datasetName="std_sku_products", payload=listing()["item"], images=[URL]),
        dict(id="cpu", datasetName="std_sku_products", payload={"title": "双肩包"}, images=[URL]),
        dict(id="small", datasetName="std_sku_products", payload={"title": "双肩包"}, images=[OTHER]),
        dict(id="bad", datasetName="std_sku_products", payload={"title": "双肩包"}, images=[URL + "/bad"]),
        dict(id="abstain", datasetName="std_sku_products", payload={"title": "腕表"}, images=[URL + "/low"]),
    ]
    db = tmp_path / "bundle"
    kwargs = dict(persist_result=False, v4_profile_dir=V4_VISUAL_PROFILE_DIR, m2_release_path=release,
                  include_images=True, default_model_name=DEFAULT_MODEL_9B, advanced_model_name=DEFAULT_MODEL_4B)
    sources = {URL: png(), OTHER: png((99, 120)), URL + "/bad": b"bad", URL + "/low": png(color="black")}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=sources[str(req.url)]))
    before = await run_offline_eval_v4(
        **kwargs, records=records, mode="mock", record_db_path=db, image_transport=transport,
        export_predictions_path=tmp_path / "before.jsonl",
    )
    assert before["summary"]["failedRecords"] == 1 and before["callStats"]["calls9bVisual"] == 2
    with patch.object(image_prep, "load_image_bytes", side_effect=AssertionError):
        after = await run_offline_eval_v4(
            **kwargs, mode="replay", replay_db_path=db, strict_manifest_records=True,
            export_predictions_path=tmp_path / "after.jsonl",
        )
    assert after["replayParity"]["matchedRecords"] == len(records)
    assert after["callStats"] == before["callStats"]
    assert (tmp_path / "before.jsonl").read_bytes() == (tmp_path / "after.jsonl").read_bytes()
    plan = V4FaultPlan([V4FaultEntry("trial", "bad_json", target_stage="visual")])
    plan.write_manifest(tmp_path / "fault.json")
    faulted = await run_offline_eval_v4(
        **kwargs, mode="replay", replay_db_path=db, fault_manifest_in=tmp_path / "fault.json",
    )
    assert faulted["faultInjection"]["allFired"] and faulted["summary"]["failedRecords"] == 2
    with pytest.raises(ReplayIntegrityError):
        await run_offline_eval_v4(**kwargs, mode="replay", replay_db_path=db,
                                  visual_plan_release=compile_m2_release(dict(releaseId="wrong"), profile=profile))


async def test_service_trial_single_batch_and_persistence(tmp_path):
    transport = MockModelTransport()
    service = ProductIntelService(tmp_path, transport=transport)
    store = service.store
    row, compiled = import_v4_bundle_to_store(store, load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))
    pid = row["id"]
    approved = compile_m2_release(dict(releaseId="fixture"), profile=compiled)
    commit_v4_chunk(store, profile_id=pid, profile_version=compiled.profile_version, items=[],
                    m2_release=approved, seed_declared_groups=True)
    store.update_settings(SETTINGS)
    app = FastAPI()
    app.include_router(create_product_intel_router(service))
    base = "/desktop/product-intel"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            client.headers["X-Product-Hub-CSRF"] = (await client.get(base + "/csrf-token")).json()["csrfToken"]
            request = dict(profileId=pid, engine="auto", persistResult=False)
            item = dict(sourceDataset="std_sku_products", item={"title": "云星 双肩包", "image_url": URL})
            single = await client.post(base + "/run-single", json=dict(request, **item))
            assert single.status_code == 200, single.text
            assert single.json()["calls"]["calls9bVisual"] == 1
            assert single.json()["trace"]["visual"]["slots"]["color"]["applied"]
            assert single.json()["attributes"]["bag_style"]["source"] != "image"
            batch = await client.post(base + "/run-batch", json=dict(request, engine="v4", items=[item]))
            assert batch.status_code == 200, batch.text
            assert batch.json()["callStats"]["calls9bVisual"] == 1
            other = batch.json()["items"][0]
            assert other["groups"]["color"]["groupCode"] == single.json()["groups"]["color"]["groupCode"]
            assert other["trace"]["visual"]["planningReleaseDigest"] == approved.release_digest
            with store._borrow_readonly_conn() as conn:
                for table in ("pi_items", "pi_jobs"):
                    assert not conn.execute("SELECT 1 FROM " + table).fetchone()
            sent = transport.call_count
            for endpoint, params in [("run-single", item), ("run-batch", dict(items=[item]))]:
                res = await client.post(f"{base}/{endpoint}", json=dict(request, persistResult=True, **params))
                assert res.status_code == 200, res.text
                data = res.json() if endpoint == "run-single" else res.json()["items"][0]
                assert data["cacheHit"] == (endpoint == "run-batch")
                assert data["attributes"]["color"]["source"] == "image"
                assert data["trace"]["visual"]["slots"]["color"]["applied"]
            assert transport.call_count == sent + 2
        with store._borrow_readonly_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM pi_jobs").fetchone()[0] == 2
    finally:
        await service.close()


async def test_no_text_call_and_unauthorized_write(profile, release):
    raw = dict(recordId="structured", sourceDataset="xbiao_watch_products", images=[URL],
               item=dict(dial_shape="圆形", movement_type="石英"))
    structured, bodies, _ = await trial(profile, release, record=raw)
    assert [schema(b)["name"] for b in bodies] == [SCHEMA_NAME]
    assert structured["calls"] == dict(calls4b=0, calls4bImage=0, calls4bText=0, calls9bText=0, calls9bVisual=1)
    assert schema(bodies[0])["schema"]["required"] == ["subject", "dial_color", "strap_material"]
    no_text = listing()
    del no_text["item"]["title"]
    result, bodies, _ = await trial(profile, release, record=no_text)
    assert result["calls"]["calls9bText"] == 0 and result["calls"]["calls9bVisual"] == 1
    assert [schema(b)["name"] for b in bodies] == ["v4_route_classification", SCHEMA_NAME]
    locked = listing(title="双肩包", properties_map={"五金颜色": "无金属"})
    result, bodies, _ = await trial(profile, release, record=locked)
    assert schema(bodies[-1])["schema"]["required"] == ["subject", "color"]
    assert result["attributes"]["hardware_color"]["conceptId"] == "hw_none"
    assert result["attributes"]["hardware_color"]["source"] != "image"
    result, bodies, _ = await trial(profile, release, record=locked, edit=lambda a: a.update(hardware_color=a["color"]))
    assert result["errorType"] == "schema_error" and not result["attributes"] and not result["groups"]
    assert result["calls"] == dict(calls4b=0, calls4bImage=0, calls4bText=0, calls9bText=1, calls9bVisual=1)


async def test_file_size_and_mock_network_guard(profile, release, tmp_path):
    with patch.object(image_prep, "MAX_DOWNLOAD_BYTES", 10):
        item, _, _ = await trial(profile, release)
        assert item["status"] == "failed" and item["trace"]["visual"]["image"]["status"] == "download_too_large"
    missing = dict(listing(), images=[str(tmp_path / "missing.png"), OTHER])
    item, _, reqs = await trial(profile, release, record=missing)
    assert not reqs and item["errorType"] == "image_fetch_failed" and item["failedStep"] == "image_fetch"
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError):
        mock = await run_offline_eval_v4(
            mode="mock", include_images=True, v4_profile_dir=V4_VISUAL_PROFILE_DIR, persist_result=False,
            m2_release_path=release, records=[dict(id="mock", datasetName="std_sku_products", payload=listing()["item"])],
        )
    assert mock["callStats"]["calls9bVisual"] == mock["callStats"]["calls4bImage"] == 1
    assert mock["summary"]["failedRecords"] == 0
