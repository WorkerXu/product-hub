"""M4 stage 1. Public configuration, invented listings, local CPU and model doubles only."""

from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from backend.product_intel_routes import create_product_intel_router
from product_intel import v4_grouping, v4_jobs
from product_intel.mock_model import MockModelTransport
from product_intel.model_client import ModelClientError
from product_intel.schemas import AttributeUpsertRequest
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_checkpoint import input_digest
from product_intel.v4_engine import (
    _compact_v4_semantic_result, _extract_single_v4_m1, finalize_and_persist_v4_chunk,
    run_batch_v4, run_single_v4,
)
from product_intel.v4_extractor import build_v4_text_extract_prompt_and_schema
from product_intel.v4_m2_release import V4M2ReleaseError, compile_m2_release
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_review_vote import DEFAULT_MODEL_4B, DEFAULT_MODEL_9B
from product_intel.v4_profile import (
    V4_VISUAL_PROFILE_DIR, V4ProfileValidationError, compile_v4_bundle, export_v4_snapshot_from_store,
    import_v4_bundle_to_store, load_v4_bundle_from_dir, load_v4_profile_from_store, validate_v4_bundle,
)
from product_intel.v4_router import build_v4_route_prompt_and_schema
from product_intel.v4_visual import build_visual_request
from product_intel.v4_visual_admission import plan_visual_admission
from product_intel.v4_visual_config import validate_visual_release


CELLS = [
    ("腕表", "strap_material", "strap", 2, "表带材质", "精钢"),
    ("箱包", "color", "bag_body", 15, "颜色", "蓝色"),
    ("箱包", "bag_style", "bag_body", 11, "包型", "双肩包"),
    ("首饰/饰品", "jewelry_style", "jewelry_body", 7, "首饰款式", "手镯"),
    ("首饰/饰品", "gemstone", "jewelry_body", 1, "宝石", "无"),
    ("服装", "color", "garment", 15, "颜色", "灰色"),
    ("服装", "apparel_style", "garment", 18, "服装款式", "袜子"),
    ("鞋靴", "color", "shoe", 15, "颜色", "灰色"),
    ("鞋靴", "shoe_style", "shoe", 7, "鞋款", "板鞋"),
    ("配饰", "color", "accessory_body", 15, "颜色", "灰色"),
    ("配饰", "accessory_style", "accessory_body", 8, "配饰款式", "丝巾扣"),
]


@pytest.fixture(scope="module")
def bundle():
    return load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR)


@pytest.fixture(scope="module")
def profile(bundle):
    return compile_v4_bundle(bundle)


@pytest.fixture(scope="module")
def release(profile):
    return compile_m2_release({"releaseId": "synthetic"}, profile=profile)


class Client:
    def __init__(self, category, *, conflict=False, fail=False, **slots):
        self.category = category
        self.conflict = conflict
        self.slots = slots
        self.fail = fail
        self.calls = []

    def has_secondary_model(self):
        return True

    async def chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs["tier"] == "advanced":
            response = dict(category=self.category, saleObject="雾星", relation="whole_product",
                            textImageConflict=self.conflict)
        else:
            assert isinstance(kwargs["user_content"], str)
            if self.fail:
                raise ModelClientError("synthetic fault")
            response = {code: self.slots.get(code, dict(source_field="", span="", value=None))
                        for code in kwargs["required_json_keys"]}
        return SimpleNamespace(parsedJson=response, model="synthetic", latencyMs=1, usage={})


def record(**item):
    return dict(recordId="fixture", item={"title": "虚构新品", **item}, sourceDataset="std_sku_products",
                images=["https://image.invalid/fixture"])


async def trial(profile, release, category, *, client=None, **item):
    result = await run_single_v4(compiled=profile, m2_release=release, model_client=client or Client(category),
                                 record=record(**item), allow_visual_routing=False)
    assert result["status"] == "ok" and result["category"] == category
    assert result["calls"]["calls9bVisual"] == result["calls"]["calls4bImage"] == 0
    return result


@pytest.mark.parametrize("category,code,part,count,label,value", CELLS)
async def test_cell(profile, release, category, code, part, count, label, value):
    slots = profile.visual_contract.branches[category]
    slot = next(s for s in slots if s.code == code)
    assert slot.part == part and len(slot.concepts) == count
    assert set(slot.observations.values()) == {None, *slot.concepts}
    assert slot.observations["unknown"] is None
    assert set(slot.abstain_tokens).isdisjoint(slot.concepts)
    assert len([cue for cue, value in slot.observations.items() if value is None]) >= 2
    for cue, supported in slot.observations.items():
        for answer in (*slot.concepts, *slot.abstain_tokens):
            expected = slot.concepts[answer] if answer == supported else None
            assert slot.supported_concept(cue, answer) == expected
    empty = await trial(profile, release, category)
    assert empty["trace"]["visual"]["eligibleCodes"] == [s.code for s in slots]
    for field_value, eligible in [("未知", True), ("0-0", True), ("星雾纹一号", False), (value, False)]:
        result = await trial(profile, release, category, properties_map={label: field_value})
        plan = result["trace"]["visual"]
        assert plan["slots"][code]["eligible"] is eligible, (field_value, plan)
        if field_value == value:
            assert result["attributes"][code]["value"] == value
            assert result["attributes"][code]["source"] == "structured"
            assert plan["slots"][code]["reason"] in ("negative", "present")
            assert result["groups"][code]["groupCode"]


def test_domain_and_versions(profile, bundle):
    contract = profile.visual_contract
    assert len(contract.manifest()) == 11
    assert profile.lexicon.version == "3.0.9"
    assert contract.lexicon_sha256 == "f445a96f2cff6ce1037173fa51705e2f626ec19205ab2491d85866b85dba6842"
    assert set(contract.branches) == set(profile.target_categories)
    disabled_expected = {
        ("腕表", "dial_color"),
        ("腕表", "dial_shape"),
        ("箱包", "hardware_color"),
        ("首饰/饰品", "color"),
    }
    for cat, slots in contract.branches.items():
        expected_codes = profile.lexicon.vision_allowed_for(cat) - {c for k, c in disabled_expected if k == cat}
        assert {s.code for s in slots} == expected_codes
    for cat, code in disabled_expected:
        a = profile.branches_by_category[cat].effective_attrs_by_code[code]
        assert a["imagePolicy"] == "never" and a["imageConfig"] == {}
    by_cat_code = {(cat, s.code): s for cat, slots in contract.branches.items() for s in slots}
    assert set(by_cat_code[("腕表", "strap_material")].concepts) == {"金属", "皮革"}
    assert by_cat_code[("腕表", "strap_material")].abstain_tokens == (
        "不确定",
        "橡胶或织物带纹理难辨",
        "怀表挂链或非表耳腕带",
    )
    assert by_cat_code[("首饰/饰品", "gemstone")].concepts == {"无": "gem_none"}
    assert set(by_cat_code[("首饰/饰品", "gemstone")].abstain_tokens) == {"见石未明", "不确定"}
    for cat in ("箱包", "服装", "鞋靴", "配饰"):
        cslot = by_cat_code[(cat, "color")]
        assert "玫瑰金色" not in cslot.concepts
        assert len(cslot.concepts) == 15
        assert cslot.abstain_tokens[:2] == ("不确定", "暖反光色温难辨")
    assert by_cat_code[("鞋靴", "color")].abstain_tokens == ("不确定", "暖反光色温难辨", "鞋底或细饰边异色")
    assert len(profile.branches_by_category["腕表"].effective_attrs) == 18
    assert json.loads(json.dumps(bundle, ensure_ascii=False)) == bundle


def changeable(bundle):
    # Public vocabulary is read-only; mutate a private copy of just the tree.
    return dict(bundle, branches=deepcopy(bundle["branches"]), rootAttributes=deepcopy(bundle["rootAttributes"]),
                globalConfig=deepcopy(bundle["globalConfig"]))


def branch(b, cat):
    return next(x for x in b["branches"] if x["routeCanonicalName"] == cat)


def attr(b, cat, code):
    return next(x for x in branch(b, cat)["attributes"] if x["code"] == code)


def test_bad_config(bundle, profile, release):
    def reject(mutator):
        b = changeable(bundle)
        a = attr(b, "箱包", "bag_style")
        mutator(b, a, a["imageConfig"])
        with pytest.raises(V4ProfileValidationError):
            validate_v4_bundle(b)

    for change in [
        lambda b, a, i: b.update(schemaVersion="v4.3"),
        lambda b, a, i: b.update(schemaVersion="v4.1"),
        lambda b, a, i: b["globalConfig"].pop("visualCompletion"),
        lambda b, a, i: b["globalConfig"]["visualCompletion"].update(version=True),
        lambda b, a, i: b["globalConfig"]["visualCompletion"].update(version=2),
        lambda b, a, i: b["globalConfig"]["visualCompletion"].update(minArea=1),
        lambda b, a, i: b["globalConfig"]["visualCompletion"].update(domainDigest="changed"),
        lambda b, a, i: b["globalConfig"]["pixelParams"].update(minArea=1),
        lambda b, a, i: b["globalConfig"]["pixelParams"].update(minTargetBoxShortEdgePx=95),
        lambda b, a, i: b["globalConfig"].pop("publicLexiconPath"),
        lambda b, a, i: a.update(multiValue=True),
        lambda b, a, i: a.update(valueType="numeric"),
        lambda b, a, i: a["parseConfig"].update(pixelParams={"minArea": 1}),
        lambda b, a, i: a.update(minBoxShortEdgePx=5),
        lambda b, a, i: a.update(imagePolicy="on_ambiguous"),
        lambda b, a, i: a["parseConfig"].update(textOnly=True),
        lambda b, a, i: a["groupingConfig"].update(granularity="specific"),
        lambda b, a, i: a.update(sortOrder=True),
        lambda b, a, i: branch(b, "箱包")["attributes"].append(a),
        lambda b, a, i: branch(b, "腕表").update(disabledAttrCodes=[]),
        lambda b, a, i: b["rootAttributes"][1].update(imagePolicy="on_missing", imageConfig=i),
        lambda b, a, i: b["rootAttributes"][0].update(imagePolicy="on_missing"),
        lambda b, a, i: i.update(part="unknown"),
        lambda b, a, i: i.update(part="strap"),
        lambda b, a, i: i.update(targetRegion="strap"),
        lambda b, a, i: i.update(valueField="risk"),
        lambda b, a, i: i.update(minPixels=22),
        lambda b, a, i: i.update(abstainToken="手提包"),
        lambda b, a, i: i.update(abstainTokens=["不确定", "手提包"]),
        lambda b, a, i: i.update(abstainTokens=["额外弃权", "不确定"]),
        lambda b, a, i: i["visualSchema"]["properties"].update(bbox={"type": "number"}),
        lambda b, a, i: i["visualSchema"]["properties"]["bagStyle"].update(minimum=1),
        lambda b, a, i: i["observationValueRules"].pop(),
        lambda b, a, i: i["observationValueRules"].append(dict(when={"observation": "unknown"}, value="手提包")),
        lambda b, a, i: i["observationValueRules"][2]["when"].update(minArea=100),
        lambda b, a, i: i["observationValueRules"][2].update(value="虚构包型"),
    ]:
        reject(change)

    for cat, code, extra in [("腕表", "strap_material", "精钢"), ("首饰/饰品", "gemstone", "钻石")]:
        b = changeable(bundle)
        config = attr(b, cat, code)["imageConfig"]
        config["visualSchema"]["properties"][config["valueField"]]["enum"].append(extra)
        config["observationValueRules"].append(dict(when={"observation": "假证据"}, value=extra))
        with pytest.raises(V4ProfileValidationError, match="domain"):
            validate_v4_bundle(b)

    with patch.object(profile.lexicon, "vision_allowed_attributes", {}):
        with pytest.raises(V4ProfileValidationError, match="matrix"):
            validate_v4_bundle(bundle, lexicon=profile.lexicon)
    with pytest.raises(V4ProfileValidationError):
        validate_visual_release(profile.visual_contract, replace(release, lexicon_manifest_sha256="other"))
    with pytest.raises(V4ProfileValidationError):
        validate_visual_release(profile.visual_contract, replace(release, release_digest="other"))
    with pytest.raises(V4M2ReleaseError, match="digest"):
        compile_m2_release(dict(release.raw_snapshot, releaseDigest="changed"), profile=profile)


async def test_order_mask_and_fictional_cues(bundle, profile, tmp_path):
    b = changeable(bundle)
    branch(b, "箱包")["disabledAttrCodes"] = ["color"]
    branch(b, "配饰")["enabled"] = False
    attr(b, "鞋靴", "color")["enabled"] = False
    a = attr(b, "腕表", "strap_material")
    a["sortOrder"] = 1
    a["imageConfig"]["textEvidence"]["patterns"] = ["星云结构(浮蓝)"]
    a["imageConfig"]["observationValueRules"][2]["when"]["observation"] = "星云开口"
    store = ProductIntelStore(tmp_path)
    p, x = import_v4_bundle_to_store(store, b, import_vocab=False)
    y = load_v4_profile_from_store(store, p["id"], verify_digest=True)
    assert y.visual_contract == x.visual_contract != profile.visual_contract
    assert y.digests == x.digests and y.approved_groups == x.approved_groups
    assert list(y.visual_contract.branches["腕表"][0].observations)[2] == "星云开口"
    assert y.visual_contract.branches["腕表"][0].code == "strap_material"
    assert y.visual_contract.branches["配饰"] == ()
    for cat in ("箱包", "鞋靴"):
        assert "color" not in y.branches_by_category[cat].effective_attrs_by_code
    r = compile_m2_release({"releaseId": "test"}, profile=y)
    result = await trial(y, r, "腕表", title="星云结构浮蓝")
    assert "strap_material" not in result["trace"]["visual"]["eligibleCodes"]
    store.close()


@pytest.mark.parametrize("cat,code,title,eligible", [
    ("腕表", "dial_color", "满钻盘", False),
    ("腕表", "dial_shape", "虚构新品", False),
    ("腕表", "strap_material", "精钢表壳", True),
    ("腕表", "strap_material", "表带:雾晶 表壳:银色", False),
    ("腕表", "strap_material", "雾晶表带", False),
    ("腕表", "strap_material", "怀表", False),
    ("腕表", "strap_material", "无表带", False),
    ("腕表", "strap_material", "腕表 钢带", False),
    ("箱包", "hardware_color", "包身黑色", False),
    ("箱包", "hardware_color", "五金颜色:未知", False),
    ("箱包", "color", "五金银色", True),
    ("箱包", "color", "五金颜色:银色", True),
    ("箱包", "color", "内衬雾晶色", True),
    ("箱包", "color", "包身蓝色 五金未知", False),
    ("箱包", "color", "包身雾晶色", False),
    ("首饰/饰品", "gemstone", "见石未明", False),
    ("首饰/饰品", "gemstone", "明确无石", False),
    ("鞋靴", "shoe_style", "生活休闲鞋", True),
    ("鞋靴", "color", "白色鞋底", True),
    ("配饰", "color", "眼镜 蓝色镜片", True),
    ("配饰", "color", "眼镜 镜片颜色:蓝色", True),
    ("服装", "color", "白色内衬", True),
])
async def test_context(profile, release, cat, code, title, eligible):
    result = await trial(profile, release, cat, title=title)
    assert (code in result["trace"]["visual"]["eligibleCodes"]) is eligible, result["trace"]["visual"]


async def test_grounding(profile, release):
    async def check_bag(title, span, value):
        client = Client("箱包", bag_style=dict(source_field="title", span=span, value=value))
        result = await trial(profile, release, "箱包", client=client, title=title)
        return result["trace"]["visual"]["slots"]["bag_style"]

    async def check_strap(title, span, value):
        client = Client("腕表", strap_material=dict(source_field="title", span=span, value=value))
        result = await trial(profile, release, "腕表", client=client, title=title)
        return result["trace"]["visual"]["slots"]["strap_material"]

    assert (await check_bag("雾晶", "雾晶", "双肩包"))["reason"] == "rejected"
    assert (await check_bag("新品", "双肩包", "双肩包"))["reason"] == "ungrounded"
    assert (await check_bag("雾晶123", "雾晶123", "雾晶123"))["reason"] == "rejected"
    assert (await check_bag("包型:未知", "未知", "未知"))["eligible"]
    assert (await check_strap("精钢表壳", "精钢", "精钢"))["eligible"]


async def test_alias_precedence_and_reprojection(profile, release):
    rules = [dict(ruleId="cloud", attrCode="color", surface="雾星", targetConceptId="color_blue")]
    approved = compile_m2_release(dict(releaseId="approved", approvedRules=rules), profile=profile)
    for extra in (dict(title="新品 雾星"), dict(properties_map={"颜色": "雾星"})):
        entry = await _extract_single_v4_m1(compiled=profile, record=record(**extra), model_client=Client("箱包"),
                                             allow_visual_routing=False, planning_release=approved)
        raw = entry["result"]
        assert raw["attributes"]["color"]["status"] == "missing"
        assert raw["trace"]["visual"]["slots"]["color"]["reason"] == "approved_alias"
        assert raw["groups"] == {}
        assert entry["earlyGroupingCpuNs"] > 0
        with patch.object(v4_grouping, "project_v4_text", side_effect=AssertionError):
            projected, stats = finalize_and_persist_v4_chunk(
                compiled=profile, extracted_entries=[entry], m2_release=approved,
            )
        assert stats["groupingAndLedgerCpuMs"] >= stats["groupingCpuMs"] >= stats["earlyGroupingCpuMs"] > 0
        assert projected[0]["attributes"]["color"]["value"] == "蓝色"
        assert "textProjection" not in json.dumps(projected)
        rerun, _ = finalize_and_persist_v4_chunk(compiled=profile, extracted_entries=[entry], m2_release=release)
        assert rerun[0]["attributes"]["color"]["status"] == "missing"
        assert rerun[0]["trace"]["visual"]["planningReleaseId"] == "approved"
        if "properties_map" in extra:
            assert raw["oovEvidences"][0]["span"] == "雾星"
            assert rerun[0]["groups"]["color"]["isPendingOov"]
            plan, _, _ = plan_visual_admission(profile, release, raw, entry["fieldTexts"], entry["binding"])
            assert plan["slots"]["color"]["reason"] == "pending"
    locked = await trial(profile, approved, "箱包", title="新品 雾星", properties_map={"颜色": "黑色"})
    assert locked["attributes"]["color"]["value"] == "黑色"
    assert locked["trace"]["visual"]["slots"]["color"]["reason"] == "present"


async def test_conflict_alias_and_text_priorities(profile, release, bundle):
    aliases = compile_m2_release(dict(releaseId="two", approvedRules=[
        dict(ruleId="a", attrCode="color", surface="雾星", targetConceptId="color_blue"),
        dict(ruleId="b", attrCode="color", surface="暮星", targetConceptId="color_red"),
    ]), profile=profile)
    result = await trial(profile, aliases, "箱包", title="雾星 暮星")
    decision = result["trace"]["visual"]["slots"]["color"]
    assert decision["reason"] == "conflict" and decision["ruleIds"] == ["a", "b"]
    assert not decision["eligible"]
    other = await trial(profile, aliases, "箱包", properties_text="五金颜色：雾星")
    assert "color" in other["trace"]["visual"]["eligibleCodes"]
    assert "hardware_color" not in other["trace"]["visual"]["eligibleCodes"]
    plain = await run_single_v4(compiled=profile, m2_release=aliases, model_client=Client("箱包"),
                                record=dict(recordId="plain", text="雾星"))
    assert plain["attributes"]["color"]["m2RuleId"] == "a"

    b = changeable(bundle)
    attr(b, "箱包", "bag_style")["parseConfig"].update(checkTextConflict=True, conflictMarksUnverifiable=True)
    alternate = compile_v4_bundle(b)
    client = Client("箱包", bag_style=dict(value="托特包", source_field="title", span="托特包"))
    res = await trial(alternate, release, "箱包", client=client, title="托特包", properties_map={"包型": "双肩包"})
    assert res["attributes"]["bag_style"]["status"] == "unverifiable"
    assert res["trace"]["visual"]["slots"]["bag_style"]["reason"] == "conflict"

    end = await trial(profile, release, "服装", title="拼色衬衫 蓝色")
    assert end["attributes"]["color"]["value"] == "蓝色"
    assert "color" not in end["trace"]["visual"]["eligibleCodes"]
    derived = await trial(profile, release, "首饰/饰品", properties_map={"贵金属材质": "18K黄金"})
    assert derived["attributes"]["color"]["source"] == "derived"
    assert "color" not in derived["trace"]["visual"]["eligibleCodes"]


async def test_no_unnecessary_projection(profile, release):
    with patch.object(v4_grouping, "project_v4_text", side_effect=AssertionError):
        entry = await _extract_single_v4_m1(
            compiled=profile, record=record(properties_map={"颜色": "黑色", "鞋款": "板鞋"}),
            model_client=Client("鞋靴"), allow_visual_routing=False, planning_release=release,
        )
        assert entry["result"]["trace"]["visual"]["eligibleCodes"] == []
        assert entry["earlyGroupingCpuNs"] == 0 and "textProjection" not in entry
    result, _ = finalize_and_persist_v4_chunk(compiled=profile, extracted_entries=[entry], m2_release=release)
    assert result[0]["groups"]["color"]["groupCode"]


async def test_no_evidence_no_upgrade_or_failure_fallback(profile, release):
    with pytest.raises(V4ProfileValidationError):
        await run_single_v4(compiled=profile, record=record(), model_client=Client("箱包"))
    for client, stage in [(Client("非主品类"), "route_excluded"), (Client("箱包", conflict=True), "route_excluded"),
                          (Client("箱包", fail=True), "text_extract")]:
        res = await run_single_v4(compiled=profile, record=record(), model_client=client,
                                  allow_visual_routing=False, m2_release=release)
        assert res["trace"]["visual"]["eligibleCodes"] == []
        assert res["trace"]["visual"]["stage"] == stage
        assert res["calls"]["calls9bVisual"] == 0
        assert (res["status"] == "failed") == client.fail
    entry = await _extract_single_v4_m1(compiled=profile, record=record(), model_client=Client("箱包"),
                                        allow_visual_routing=False, planning_release=release)
    res = entry["result"]
    del res["trace"]["extract"]["visualEvidence"]["color"]
    res["attributes"]["bag_style"]["status"] = "unverifiable"
    plan, _, _ = plan_visual_admission(profile, release, res, entry["fieldTexts"], entry["binding"])
    assert plan["eligibleCodes"] == []
    assert plan["slots"]["color"]["reason"] == "missing_evidence_audit"
    assert plan["slots"]["bag_style"]["eligible"] is False
    jentry = await _extract_single_v4_m1(compiled=profile, record=record(), model_client=Client("首饰/饰品"),
                                         allow_visual_routing=False, planning_release=release)
    jres = jentry["result"]
    del jres["trace"]["extract"]["visualEvidence"]["jewelry_style"]
    jplan, _, _ = plan_visual_admission(profile, release, jres, jentry["fieldTexts"], jentry["binding"])
    assert jplan["eligibleCodes"] == ["gemstone"]
    assert jplan["slots"]["jewelry_style"]["reason"] == "missing_evidence_audit"
    assert "color" not in jplan["slots"]


async def test_legacy(profile, release):
    old = compile_v4_bundle(load_v4_bundle_from_dir())
    assert old.visual_contract is None
    assert old.digests["bundleDigest"] == "29da500796bdf6ceb87a4f10da1a050f59119140443628b799780e43289a3c78"
    assert build_v4_route_prompt_and_schema(old) == build_v4_route_prompt_and_schema(profile)
    for cat in profile.target_categories:
        before, after = (c.branches_by_category[cat] for c in (old, profile))
        assert build_v4_text_extract_prompt_and_schema(before, before.effective_attrs) == \
            build_v4_text_extract_prompt_and_schema(after, after.effective_attrs)
    probe = old.branches_by_category["腕表"].effective_attrs_by_code["dial_shape"]
    assert "椭圆形" in build_visual_request([probe], 96)[0]
    configs = [v4_jobs.extraction_config(c, models={}, request={}, images=False) for c in (old, profile)]
    assert configs[0] == dict(engine="v4.1", profileVersion=1, models={}, request={}, digests=old.digests, images=False)
    assert configs[1]["visualContractDigest"] == profile.visual_contract.digest
    digests = [input_digest(dict(scope={}, config=cfg), record()) for cfg in configs]
    assert digests[0] == "827bbbab1fdc0cf6f9ee40cdea210aae6bff0681fd80c0863f5ef500ee5ae31b"
    assert digests[0] != digests[1]
    old_result = await run_single_v4(compiled=old, record=record(), model_client=Client("腕表"),
                                      allow_visual_routing=False)
    assert "visual" not in _compact_v4_semantic_result(old_result)
    assert "visualEvidence" not in old_result["trace"]["extract"]
    old309 = compile_v4_bundle(load_v4_bundle_from_dir(lexicon_dir="docs/attr-vocab/v3.0.9"))
    assert old309.visual_contract is None
    assert old309.digests["extractionPolicyDigest"] == old.digests["extractionPolicyDigest"]
    assert old309.digests["lexiconManifestSha256"] == profile.visual_contract.lexicon_sha256
    assert old309.digests["bundleDigest"] != profile.digests["bundleDigest"]
    batch = await run_batch_v4(compiled=profile, records=[record()], model_client=Client("腕表"),
                               allow_visual_routing=False, m2_release=release, capture_m1_semantic_digest=True)
    assert batch["callStats"]["calls9bVisual"] == 0
    assert batch["ledgerStats"]["earlyGroupingCpuMs"] > 0
    assert batch["items"][0]["_m1SemanticDigest"]
    assert batch["items"][0]["trace"]["visual"]["eligibleCodes"] == ["strap_material"]


async def test_api_and_sqlite_roundtrip(bundle, tmp_path):
    transport = MockModelTransport()
    svc = ProductIntelService(tmp_path, transport=transport)
    store = svc.store
    profile, compiled = import_v4_bundle_to_store(store, bundle)
    pid = profile["id"]
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    api = "/desktop/product-intel"
    url = f"{api}/profiles/{pid}/attributes"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.headers["X-Product-Hub-CSRF"] = (await client.get(api + "/csrf-token")).json()["csrfToken"]
        for node in store.get_profile_tree(pid)["nodes"]:
            for definition in node["attributes"]:
                if definition["imagePolicy"] == "never":
                    continue
                payload = {k: v for k, v in definition.items() if k in AttributeUpsertRequest.model_fields}
                payload = json.loads(json.dumps(payload), parse_float=_browser_number)
                response = await client.post(url, json=payload)
                assert response.status_code == 200, response.text
                patch_data = dict(parseConfig={}, imageConfig={}, groupingConfig={})
                response = await client.put(url + "/" + definition["id"], json=patch_data)
                assert response.status_code == 200, response.text
                for key in patch_data:
                    assert response.json()["attribute"][key] == definition[key]
        snapshot = export_v4_snapshot_from_store(store, pid)
        after = load_v4_profile_from_store(store, pid, verify_digest=True)
        assert snapshot["digests"] == compiled.digests == after.digests
        assert compile_v4_bundle(snapshot).visual_contract == after.visual_contract == compiled.visual_contract
        assert compiled.bindings_by_dataset == after.bindings_by_dataset
        frozen = compile_m2_release(dict(releaseId="fixture"), profile=after)
        commit_v4_chunk(store, profile_id=pid, profile_version=after.profile_version, items=[],
                        m2_release=frozen, seed_declared_groups=True)
        store.update_settings(dict(engineMode="v4", defaultModel=dict(baseUrl="http://test/v1", model=DEFAULT_MODEL_9B),
                                   advancedModel=dict(enabled=True, enableThinking=False, baseUrl="http://test/v1",
                                                      model=DEFAULT_MODEL_4B)))
        for engine in ("auto", "v4"):
            res = await client.post(f"{api}/run-single", json=dict(
                profileId=pid, item={"title": "星雾 双肩包"}, sourceDataset="std_sku_products",
                engine=engine, persistResult=False,
            ))
            assert res.status_code == 200, res.text
            assert res.json()["trace"]["visual"]["eligibleCodes"] == ["color"]
        with store._borrow_readonly_conn() as conn:
            assert not conn.execute("select 1 from pi_items").fetchone()
            assert not conn.execute("select 1 from pi_jobs").fetchone()

        saved_item = await svc.process_single(profile_id=pid, item={"title": "双肩包"}, persist_result=True)
        assert saved_item["status"] == "ok" and saved_item["itemId"]

        numeric = next(a for node in store.get_profile_tree(pid)["nodes"] for a in node["attributes"]
                       if a["valueType"] == "numeric" and "minValue" in a["parseConfig"])
        payload = {k: v for k, v in numeric.items() if k in AttributeUpsertRequest.model_fields}
        payload["parseConfig"] = {"minValue": None}
        response = await client.post(url, json=payload)
        assert response.status_code == 200, response.text
        expected = dict(numeric["parseConfig"])
        del expected["minValue"]
        assert response.json()["attribute"]["parseConfig"] == expected
        saved = next(a for node in store.get_profile_tree(pid)["nodes"] for a in node["attributes"]
                     if a["id"] == numeric["id"])
        assert saved["parseConfig"] == expected
    await svc.close()


def _browser_number(token):
    value = float(token)
    return int(value) if value.is_integer() else value
