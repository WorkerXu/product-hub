"""Comprehensive unit, contract, zero-hardcode, and A11 fault-injection tests for V4 M1."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
from typing import Any

import httpx
import pytest

from product_intel.mock_model import MockModelTransport
from product_intel.model_client import (
    ModelClient,
    ModelHttpError,
    ModelJsonParseError,
    ModelReplayMissError,
    ModelSchemaError,
    ModelTimeoutError,
    ModelTruncationError,
)
from product_intel.offline_eval import run_offline_eval_v4
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import run_batch_v4, run_single_v4
from product_intel.v4_export import (
    export_v4_predictions_jsonl,
    result_to_prediction_record,
    validate_v4_prediction_record,
)
from product_intel.v4_parsers import (
    apply_text_cleaners,
    check_refinement_relation,
    derive_coarse_category,
    parse_composite_axis_columns,
    parse_decimal_measure,
    parse_identifier_value,
    parse_multi_value_slot,
    parse_pattern_value,
    verify_span_in_fields,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    V4ProfileValidationError,
    compile_v4_bundle,
    export_v4_snapshot_from_store,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
    validate_v4_bundle,
)
from product_intel.v4_router import extract_record_fields, route_cpu


def _make_v4_settings() -> dict[str, Any]:
    return {
        **DEFAULT_MODEL_SETTINGS,
        "engineMode": "v4",
        "defaultModel": {
            **DEFAULT_MODEL_SETTINGS["defaultModel"],
            "baseUrl": "http://mock.local/v1",
            "model": "tencent/WeMM-Ecom-9B-FP8",
        },
        "advancedModel": {
            **DEFAULT_MODEL_SETTINGS["advancedModel"],
            "enabled": True,
            "baseUrl": "http://mock.local/v1",
            "model": "Qwen/Qwen3-VL-4B-Instruct-FP8",
            "enableThinking": False,
        },
    }


def _json_completion_response(payload_obj: Any, *, finish_reason: str = "stop", raw_content: str | None = None) -> httpx.Response:
    content = raw_content if raw_content is not None else json.dumps(payload_obj, ensure_ascii=False)
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": finish_reason,
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        },
    )


# ------------------------------------------------------------------------------
# 1. Profile Configuration, Validation, SQLite Import & Zero-Hardcode Checks
# ------------------------------------------------------------------------------


def test_v4_profile_load_validate_and_sqlite_roundtrip(tmp_path: Path) -> None:
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    compiled = compile_v4_bundle(bundle)

    assert compiled.target_categories == ("腕表", "箱包", "首饰/饰品", "服装", "鞋靴", "配饰")
    assert compiled.terminal_category == "非主品类"
    assert len(compiled.pixel_params) == 5

    # Verify exact spec 1.2 image-allowed whitelists
    expected_img = {
        "腕表": {"dial_color", "dial_shape", "strap_material"},
        "箱包": {"bag_style", "color", "hardware_color"},
        "首饰/饰品": {"jewelry_style", "color", "gemstone"},
        "服装": {"apparel_style", "color"},
        "鞋靴": {"shoe_style", "color"},
        "配饰": {"accessory_style", "color"},
        "非主品类": set(),
    }
    for cat, exp_set in expected_img.items():
        br = compiled.branches_by_category[cat]
        actual = {a["code"] for a in br.effective_attrs if a.get("imagePolicy") != "never"}
        assert actual == exp_set, f"Mismatch for {cat}: {actual} != {exp_set}"

    # Verify watch disables shared color & material and has exactly 18 active attributes
    watch_br = compiled.branches_by_category["腕表"]
    assert len(watch_br.effective_attrs) == 18
    assert "color" not in watch_br.effective_attrs_by_code
    assert "material" not in watch_br.effective_attrs_by_code
    assert watch_br.effective_attrs_by_code["brand"]["imagePolicy"] == "never"

    # Import into isolated SQLite and round-trip verify exact digests
    store = ProductIntelStore(tmp_path)
    prof, c1 = import_v4_bundle_to_store(store, bundle)
    c2 = load_v4_profile_from_store(store, prof["id"], verify_digest=True)
    assert c1.digests == c2.digests
    assert len(c2.bindings_by_dataset) == 4

    snap = export_v4_snapshot_from_store(store, prof["id"])
    assert snap["digests"] == c1.digests
    assert len(snap["vocabGroups"]) >= 100


def test_v4_profile_validation_catches_conflicts_cycles_and_visual_violations() -> None:
    base = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)

    # 1. Alias conflict within same (attrCode, scopeKey)
    bad_alias = deepcopy(base)
    bad_alias["vocabGroups"].append(
        {
            "attrCode": "color",
            "scopeKey": "",
            "groupCode": "color_conflict_test",
            "canonicalName": "测试色",
            "status": "active",
            "aliases": ["米白色"],  # already mapped to color_white
        }
    )
    with pytest.raises(V4ProfileValidationError, match="Alias conflict"):
        validate_v4_bundle(bad_alias)

    # 2. Visual permission violation on textOnly attribute
    bad_vis = deepcopy(base)
    for b in bad_vis["branches"]:
        if b["routeCanonicalName"] == "腕表":
            for a in b["attributes"]:
                if a["code"] == "case_diameter_mm":
                    a["imagePolicy"] = "on_missing"
    with pytest.raises(V4ProfileValidationError, match="Visual permission violation"):
        validate_v4_bundle(bad_vis)

    # 3. Cyclic scopeAttrCodes
    bad_cycle = deepcopy(base)
    for a in bad_cycle["rootAttributes"]:
        if a["code"] == "brand":
            a["scopeAttrCodes"] = ["series"]
    with pytest.raises(V4ProfileValidationError, match="Cyclic scopeAttrCodes"):
        validate_v4_bundle(bad_cycle)

    # 4. Pixel params > 5
    bad_px = deepcopy(base)
    bad_px["globalConfig"]["pixelParams"]["extraParam6"] = 42
    with pytest.raises(V4ProfileValidationError, match="pixelParams"):
        validate_v4_bundle(bad_px)


def test_v4_engine_modules_zero_hardcoded_domain_terms() -> None:
    """Audit all V4 engine source files for zero hardcoded domain vocabulary."""
    engine_dir = Path(__file__).resolve().parents[1] / "product_intel"
    v4_files = [
        "v4_profile.py",
        "v4_lexicon.py",
        "v4_parsers.py",
        "v4_router.py",
        "v4_extractor.py",
        "v4_export.py",
        "v4_engine.py",
        "v4_fault_injection.py",
    ]
    forbidden_terms = [
        "腕表", "箱包", "首饰", "服装", "鞋靴", "配饰", "非主品类",
        "劳力士", "卡地亚", "爱马仕", "路易威登", "古驰", "香奈儿",
        "精钢", "玫瑰金", "铂金", "牛皮", "鳄鱼皮", "围巾", "怀表", "拉杆箱",
        "表径", "表盘", "表带", "机芯", "座钟", "摇表器", "无镶嵌",
        "rolex", "cartier", "hermes", "gucci", "watch", "handbag", "jewelry", "bracelet", "necklace",
    ]
    for fname in v4_files:
        text = (engine_dir / fname).read_text(encoding="utf-8")
        low = text.lower()
        for term in forbidden_terms:
            if term.isascii():
                hit = re.search(rf"\b{re.escape(term)}\b", low) is not None
            else:
                hit = term in text
            assert not hit, f"Hardcoded domain term {term!r} found in {fname}!"


def test_v4_engine_runs_on_fictional_category_profile() -> None:
    """Prove engine works cleanly on a completely fictional category config (zero domain coupling)."""
    fictional_bundle = {
        "schemaVersion": "v4.1",
        "profile": {"name": "虚构品类测试", "description": "虚构品类验证", "discoverUndiscovered": False},
        "globalConfig": {
            "unknownSentinels": ["", "null", "未知"],
            "defaultNegativeSentinels": ["无"],
            "explicitOtherTokens": ["其他"],
            "pixelParams": {
                "minOriginalShortEdgePx": 100,
                "sharpnessThumbPx": 256,
                "minSharpnessEdgeVar": 10,
                "minTargetBoxShortEdgePx": 96,
                "maxModelPixels": 200704,
            },
        },
        "bindings": [
            {
                "datasetName": "fictional_ds",
                "textFields": ["title", "maker", "sku", "power_spec"],
                "imageFields": [],
                "fieldContracts": {
                    "descriptiveTextFields": ["title"],
                    "ignoreFields": ["internal_id"],
                },
            }
        ],
        "rootAttributes": [
            {
                "code": "category",
                "label": "类别",
                "valueType": "enum",
                "required": True,
                "sortOrder": 0,
                "imagePolicy": "on_ambiguous",
                "groupingConfig": {"archetype": "route"},
                "parseConfig": {
                    "routeConfig": {
                        "terminalCategory": "域外品",
                        "targetCategories": ["烘焙机", "冲煮壶"],
                        "saleObjectTerms": {
                            "烘焙机": ["咖啡烘焙机", "烘焙机"],
                            "冲煮壶": ["手冲壶", "冲煮壶"],
                            "域外品": ["过滤纸"],
                        },
                        "standalonePartCues": ["替换滤网"],
                        "alwaysEscalateSubstrings": [],
                    }
                },
            },
            {
                "code": "maker",
                "label": "制造商",
                "valueType": "text",
                "sortOrder": 10,
                "imagePolicy": "never",
                "sourceFieldHints": ["maker"],
                "parseConfig": {"structuredMode": "lock"},
            },
        ],
        "branches": [
            {
                "name": "烘焙机",
                "routeAttrCode": "category",
                "routeCanonicalName": "烘焙机",
                "sortOrder": 10,
                "terminal": False,
                "disabledAttrCodes": [],
                "attributes": [
                    {
                        "code": "wattage",
                        "label": "功率",
                        "valueType": "numeric",
                        "sortOrder": 20,
                        "imagePolicy": "never",
                        "sourceFieldHints": ["power_spec"],
                        "parseConfig": {
                            "structuredMode": "lock",
                            "textOnly": True,
                            "measureKind": "scalar",
                            "targetUnit": "W",
                            "requireUnit": True,
                            "unitConversions": {"w": "1", "kw": "1000"},
                            "minValue": 100,
                            "maxValue": 10000,
                            "maxDecimals": 0,
                        },
                    }
                ],
            },
            {
                "name": "冲煮壶",
                "routeAttrCode": "category",
                "routeCanonicalName": "冲煮壶",
                "sortOrder": 20,
                "terminal": False,
                "disabledAttrCodes": [],
                "attributes": [],
            },
            {
                "name": "域外品",
                "routeAttrCode": "category",
                "routeCanonicalName": "域外品",
                "sortOrder": 99,
                "terminal": True,
                "disabledAttrCodes": ["maker"],
                "attributes": [],
            },
        ],
        "vocabGroups": [],
    }
    compiled = compile_v4_bundle(fictional_bundle)
    transport = MockModelTransport()
    client = ModelClient(settings=_make_v4_settings(), transport=transport)
    rec = {
        "recordId": "fic_1",
        "sourceDataset": "fictional_ds",
        "item": {"internal_id": 999, "title": "AromaLab 咖啡烘焙机 1.5kW", "maker": "AromaLab", "power_spec": "1.5kW"},
        "images": [],
    }
    res = asyncio.run(run_single_v4(compiled=compiled, record=rec, model_client=client, allow_visual_routing=False))
    assert res["status"] == "ok"
    assert res["category"] == "烘焙机"
    assert res["calls"]["calls4b"] == 0
    assert res["calls"]["calls9bText"] == 0
    assert res["attributes"]["maker"]["value"] == "AromaLab"
    assert res["attributes"]["wattage"]["value"] == "1500W"


# ------------------------------------------------------------------------------
# 2. Primary Sale-Object Routing (CPU + 4B Escalation)
# ------------------------------------------------------------------------------


def test_v4_cpu_routing_spec_1_2_rules() -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    cases = [
        # Accessory overrides even when source category is 首饰/饰品
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Aurelia 金属边框太阳眼镜 AC-1001"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Solstice 羊绒围巾 黑色"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Vesper 格纹皮带 腰带 BL-2002"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Nordic 渔夫帽 黑色"}, "配饰"),
        ("lxa_market_products", {"category_name": "配饰", "title": "Caelum 钢笔 书写系列 PN-3003"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Aurelia 星芒 包挂件"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Vesper 皮革钥匙扣 KC-4004"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Solstice 刺绣宽肩带 包肩带"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "Nordic 编织手机挂绳"}, "配饰"),
        # Socks & sleeveless cape -> 服装
        ("lxa_market_products", {"category_name": "服装", "title": "Aurelia 提花棉质袜子 男款 黑色"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Solstice 黑色连裤袜 女款"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Vesper 羊绒无袖斗篷 女款 卡其色"}, "服装"),
        # Pocket watch -> 腕表
        ("std_sku_products", {"category_name": "腕表", "title": "Caelum 18K黄金怀表 PW-5005"}, "腕表"),
        # Complete watch whose title ends with 橡胶表带, backed by watch specs -> 腕表 (CPU 0 calls)
        ("xbiao_watch_products", {"title": "诺迪领航系列WT-6006(橡胶表带)", "movement_type": "自动机械", "case_diameter_raw": "43毫米", "case_material": "精钢"}, "腕表"),
        # Suitcase -> 箱包
        ("ahs_unmapped_sku_products", {"category_name": "拉杆箱", "parent_category_name": "箱包", "title": "Nordic 银色 铝镁合金 拉杆箱 26寸"}, "箱包"),
    ]
    for ds, payload, exp_cat in cases:
        binding = compiled.bindings_by_dataset.get(ds)
        rec = {"recordId": "r", "sourceDataset": ds, "item": payload, "images": []}
        ft, nkv, _ = extract_record_fields(rec, binding)
        res = route_cpu(compiled, rec, ft, nkv, binding)
        assert res["resolved"] is True, f"Expected CPU resolve for {payload['title']}, got {res}"
        assert res["category"] == exp_cat, f"Wrong category for {payload['title']}: {res['category']} != {exp_cat}"


def test_v4_ambiguous_items_escalate_to_4b() -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    ambiguous_cases = [
        # Brand+model only in mixed std_sku jewelry -> MUST escalate with image
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "brand_name": "Aurelia", "model": "AX-1001", "title": "Aurelia AX-1001"}, True),
        # Standalone watch strap -> MUST escalate
        ("ahs_unmapped_sku_products", {"title": "原装适配远航系列20mm橡胶替换表带 含折叠表扣"}, True),
        # Watch box / winder -> MUST escalate
        ("lxa_market_products", {"category_name": "箱包", "title": "Vesper 8位 腕表箱 小牛皮"}, True),
        ("ahs_unmapped_sku_products", {"title": "静音双表位自动机械表摇表器 上链盒 腕表收纳盒"}, True),
        # Ambiguous non-target (e.g. lifestyle/gift or watch-box edge) escalates to 4B,
        # while explicit clocks/cups/speakers resolve directly on CPU to 非主品类.
        # Series mentions watch while sale object is wallet -> MUST escalate (text-only enough)
        ("std_sku_products", {"category_name": "箱包", "title": "Aurelia 星环高级珠宝腕表系列 WL-7007 钱包"}, False),
    ]
    for ds, payload, exp_need_img in ambiguous_cases:
        binding = compiled.bindings_by_dataset.get(ds)
        rec = {"recordId": "r", "sourceDataset": ds, "item": payload, "images": []}
        ft, nkv, _ = extract_record_fields(rec, binding)
        res = route_cpu(compiled, rec, ft, nkv, binding)
        assert res["resolved"] is False, f"Should escalate to 4B for {payload['title']}"
        assert res["needImage"] is exp_need_img, f"Unexpected needImage for {payload['title']}: {res}"


def test_v4_non_target_terminates_with_zero_9b_calls() -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    def _injector(body: dict[str, Any], _n: int) -> httpx.Response:
        return _json_completion_response(
            {
                "saleObject": "座钟",
                "evidence": "空气钟座钟",
                "relation": "out_of_scope",
                "category": "非主品类",
                "textImageConflict": False,
                "confidence": "high",
            }
        )

    transport = MockModelTransport(fault_injector=_injector)
    client = ModelClient(settings=_make_v4_settings(), transport=transport)
    # 1. Explicit non-target clock resolves directly on CPU -> 非主品类 with 0 4B and 0 9B calls
    rec_clock = {
        "recordId": "nt_clock",
        "sourceDataset": "std_sku_products",
        "item": {"category_name": "腕表", "title": "Solstice 空气钟 座钟 CLK-1001"},
        "images": [],
    }
    res_clock = asyncio.run(run_single_v4(compiled=compiled, record=rec_clock, model_client=client, allow_visual_routing=False))
    assert res_clock["status"] == "ok"
    assert res_clock["category"] == "非主品类"
    assert res_clock["attributes"] == {}
    assert res_clock["calls"]["calls4b"] == 0
    assert res_clock["calls"]["calls9bText"] == 0

    # 2. Ambiguous non-target watch box escalates to 4B -> 非主品类 with 1 4B and 0 9B calls
    rec = {
        "recordId": "nt_1",
        "sourceDataset": "ahs_unmapped_sku_products",
        "item": {"title": "静音双表位自动机械表摇表器 上链盒 腕表收纳盒"},
        "images": [],
    }
    res = asyncio.run(run_single_v4(compiled=compiled, record=rec, model_client=client, allow_visual_routing=False))
    assert res["status"] == "ok"
    assert res["category"] == "非主品类"
    assert res["attributes"] == {}
    assert res["calls"]["calls4b"] == 1
    assert res["calls"]["calls9bText"] == 0
    pred = result_to_prediction_record(res)
    assert pred == {"record_id": "nt_1", "category": "非主品类", "item_status": "ok", "attributes": {}, "groups": {}}


# ------------------------------------------------------------------------------
# 3. Review #4: Tolerant Span, Coarse->Fine Refinement, Jewelry Derivation, Hard Params
# ------------------------------------------------------------------------------


def test_v4_tolerant_span_grounding_and_single_field_guard() -> None:
    fields = {
        "title": "LONGINES 浪琴　优雅系列 316L 精钢 （自动机械）",
        "properties_map.表径": "41.00 毫米 x 47.40 毫米",
        "properties_map.表壳材质": "精钢",
    }
    # Fullwidth/whitespace/punctuation tolerance
    ok, mf, fb, _ = verify_span_in_fields("41.00毫米×47.40毫米", "properties_map.表径", fields)
    assert ok and mf == "properties_map.表径" and not fb

    # Parent map prefix match ("properties_map" -> "properties_map.表径")
    ok2, mf2, fb2, _ = verify_span_in_fields("41.00 毫米 x 47.40 毫米", "properties_map", fields)
    assert ok2 and mf2 == "properties_map.表径" and not fb2

    # Same-record whitelisted field fallback when model cited wrong field name
    ok3, mf3, fb3, _ = verify_span_in_fields("316L精钢", "properties_map.表壳材质", fields)
    assert ok3 and mf3 == "title" and fb3

    # Hallucinated span rejected
    ok4, _, _, _ = verify_span_in_fields("904L精钢", "title", fields)
    assert not ok4

    # Cross-field stitched span rejected (316L精钢 in title + 41.00毫米 in properties_map.表径)
    ok5, _, _, _ = verify_span_in_fields("316L精钢 41.00毫米", "title", fields)
    assert not ok5


def test_v4_structured_coarse_refinement_and_jewelry_derivation() -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    # Case 1: Watch structured "钢" refined to "316L精钢" from title
    def _watch_injector(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        req_keys = (rf.get("schema") or {}).get("required") or []
        ans: dict[str, Any] = {}
        for k in req_keys:
            if k == "case_material":
                ans[k] = {"source_field": "title", "span": "316L精钢", "value": "316L精钢"}
            elif k == "functions":
                ans[k] = {"source_field": "", "span": "", "values": []}
            else:
                ans[k] = {"source_field": "", "span": "", "value": None}
        return _json_completion_response(ans)

    client1 = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_watch_injector))
    watch_rec = {
        "recordId": "w_ref_1",
        "sourceDataset": "std_sku_products",
        "item": {
            "category_name": "腕表",
            "brand_name": "Tissot/天梭",
            "model": "MOD-100.200.01",
            "title": "Tissot/天梭 星环 316L精钢 自动机械 腕表",
            "properties_map": {"表壳材质": "精钢", "机芯类型": "自动机械", "表径": "40毫米"},
        },
        "images": [],
    }
    res1 = asyncio.run(run_single_v4(compiled=compiled, record=watch_rec, model_client=client1, allow_visual_routing=False))
    assert res1["status"] == "ok"
    assert res1["category"] == "腕表"
    assert res1["attributes"]["case_material"]["value"] == "316L精钢"
    assert res1["attributes"]["case_material"].get("refinedFromStructured") == "精钢"
    assert res1["attributes"]["case_diameter_mm"]["value"] == "40mm"

    # Case 2: Jewelry structured "K金" refined to "18K玫瑰金" -> metal="18K玫瑰金", material="贵金属", gemstone="无" (from 无镶嵌)
    def _jewelry_injector(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        req_keys = (rf.get("schema") or {}).get("required") or []
        ans: dict[str, Any] = {k: {"source_field": "", "span": "", "value": None} for k in req_keys}
        if "jewelry_style" in ans:
            ans["jewelry_style"] = {"source_field": "title", "span": "耳环", "value": "耳环"}
        if "metal" in ans:
            ans["metal"] = {"source_field": "title", "span": "18K玫瑰金", "value": "18K玫瑰金"}
        if "gemstone" in ans:
            ans["gemstone"] = {"source_field": "title", "span": "无镶嵌", "value": "无"}
        return _json_completion_response(ans)

    client2 = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_jewelry_injector))
    jwl_rec = {
        "recordId": "j_ref_1",
        "sourceDataset": "lxa_market_products",
        "item": {
            "category_name": "首饰",
            "brand_name": "Tiffany/蒂芙尼",
            "series_name": "Atlas®系列",
            "material_name": "K金",
            "title": "TIFFANY & CO.蒂芙尼 Atlas® X 圈形 18K玫瑰金 无镶嵌 耳环 女款",
        },
        "images": [],
    }
    res2 = asyncio.run(run_single_v4(compiled=compiled, record=jwl_rec, model_client=client2, allow_visual_routing=False))
    assert res2["status"] == "ok"
    assert res2["category"] == "首饰/饰品"
    assert res2["attributes"]["metal"]["value"] == "18K玫瑰金"
    assert res2["attributes"]["material"]["value"] == "贵金属"
    assert res2["attributes"]["material"]["source"] == "derived"
    assert res2["attributes"]["gemstone"]["value"] == "无"

    # Case 3: Non-precious jewelry -> metal MUST be MISSING, material="珐琅"
    def _non_precious_injector(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        req_keys = (rf.get("schema") or {}).get("required") or []
        ans: dict[str, Any] = {k: {"source_field": "", "span": "", "value": None} for k in req_keys}
        if "jewelry_style" in ans:
            ans["jewelry_style"] = {"source_field": "title", "span": "手镯", "value": "手镯"}
        if "material" in ans:
            ans["material"] = {"source_field": "title", "span": "珐琅", "value": "珐琅"}
        if "metal" in ans:
            # Even if model mistakenly outputs 珐琅 into metal, includePatterns/excludePatterns reject it!
            ans["metal"] = {"source_field": "title", "span": "珐琅", "value": "珐琅"}
        return _json_completion_response(ans)

    client3 = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_non_precious_injector))
    jwl_np = {
        "recordId": "j_np_1",
        "sourceDataset": "ahs_unmapped_sku_products",
        "item": {
            "category_name": "首饰",
            "parent_category_name": "饰品",
            "brand_name": "HERMES/爱马仕",
            "properties_map": {"大小": "70"},
            "title": "Uni HERMES Cartes a Jouer 珐琅 手镯 70",
        },
        "images": [],
    }
    res3 = asyncio.run(run_single_v4(compiled=compiled, record=jwl_np, model_client=client3, allow_visual_routing=False))
    assert res3["status"] == "ok"
    assert res3["attributes"]["metal"]["status"] == "missing"
    assert res3["attributes"]["material"]["value"] == "珐琅"
    assert res3["attributes"]["ring_or_size"]["value"] == "70"


def test_v4_decimal_multi_axis_and_hard_parameter_parsers() -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    watch_br = compiled.branches_by_category["腕表"]
    bag_br = compiled.branches_by_category["箱包"]
    jwl_br = compiled.branches_by_category["首饰/饰品"]
    app_br = compiled.branches_by_category["服装"]

    diam_cfg = watch_br.effective_attrs_by_code["case_diameter_mm"]["parseConfig"]
    assert parse_decimal_measure("40毫米", diam_cfg)["value"] == "40mm"
    assert parse_decimal_measure("4.2cm", diam_cfg)["value"] == "42mm"
    assert parse_decimal_measure("38.00 毫米 x 44.50 毫米", diam_cfg)["value"] == "38×44.5mm"
    assert parse_decimal_measure("32.00x36.40mm", diam_cfg)["value"] == "32×36.4mm"
    assert parse_decimal_measure("长39.6mm 宽34mm", diam_cfg)["value"] == "39.6×34mm"
    # Missing unit MUST be rejected
    assert parse_decimal_measure("40", diam_cfg)["status"] == "missing"

    wr_cfg = watch_br.effective_attrs_by_code["water_resistance"]["parseConfig"]
    assert parse_decimal_measure("10ATM", wr_cfg)["value"] == "100m"
    assert parse_decimal_measure("5Bar", wr_cfg)["value"] == "50m"
    assert parse_decimal_measure("100", wr_cfg)["status"] == "missing"

    pr_cfg = watch_br.effective_attrs_by_code["power_reserve"]["parseConfig"]
    assert parse_decimal_measure("3天", pr_cfg)["value"] == "72小时"
    assert parse_decimal_measure("70h", pr_cfg)["value"] == "70小时"

    dim_cfg = bag_br.effective_attrs_by_code["dimensions_cm"]["parseConfig"]
    assert parse_decimal_measure("长24 x 高14 x 宽8.5 cm", dim_cfg)["value"] == "24×14×8.5cm"
    assert parse_decimal_measure("28.0 x 24.5 x 8.5 厘米", dim_cfg)["value"] == "28×24.5×8.5cm"
    assert parse_decimal_measure("26寸", dim_cfg)["value"] == "26寸"
    # Unitless free text MUST be rejected!
    assert parse_decimal_measure("28*21", dim_cfg)["status"] == "missing"

    # Structured lxa L/W/H contract
    lxa_contract = compiled.bindings_by_dataset["lxa_market_products"]["fieldContracts"]["compositeAxisContracts"]["dimensions_cm"]
    assert parse_composite_axis_columns({"size_length": "24.00", "size_width": "10.00", "size_height": "18.00"}, lxa_contract, dim_cfg)["value"] == "24×10×18cm"
    assert parse_composite_axis_columns({"size_length": "0.00", "size_width": "0.00", "size_height": "0.00"}, lxa_contract, dim_cfg) is None

    # Season / season_year / ring_or_size
    sy_cfg = bag_br.effective_attrs_by_code["season_year"]["parseConfig"]
    assert parse_pattern_value("2020年", sy_cfg)["value"] == "2020年"
    assert parse_pattern_value("SS20", sy_cfg)["value"] == "SS20"
    assert parse_pattern_value("20C", sy_cfg)["status"] == "missing"

    sea_cfg = app_br.effective_attrs_by_code["season"]["parseConfig"]
    assert parse_pattern_value("fw22", sea_cfg)["value"] == "FW22"
    assert parse_pattern_value("冬季", sea_cfg)["value"] == "冬季"

    ring_cfg = jwl_br.effective_attrs_by_code["ring_or_size"]["parseConfig"]
    assert parse_pattern_value("58", ring_cfg)["value"] == "58"
    assert parse_pattern_value("均码", ring_cfg)["value"] == "均码"
    # Bare trailing "F" without 均码/size-field context is rejected per conventions §3.3
    assert parse_pattern_value("f", ring_cfg)["status"] == "missing"
    assert parse_pattern_value("F", ring_cfg, span="F", source_field="properties_text.大小")["value"] == "均码"
    assert parse_pattern_value("925", ring_cfg)["status"] == "missing"

    # Labeled width + depth + height preserves all 3 axes in source appearance order per conventions §7.2
    assert parse_decimal_measure("高度：10厘米 x 宽度：23.5厘米 x 深度：10厘米", dim_cfg)["value"] == "10×23.5×10cm"
    assert parse_decimal_measure("宽 5 英寸 x 高 8.5 英寸 x 深 6 英寸", dim_cfg)["value"] == "5×8.5×6英寸"
    # Watch triple-axis diameter takes leading 2 axes (width × length)
    assert parse_decimal_measure("43.0 x 49.4 x 10.4毫米", diam_cfg)["value"] == "43×49.4mm"


def test_v4_round2_domain_guards_from_config() -> None:
    """Verify config-driven guards against color/metal leakage, false hardware_color, movement in functions, and model codes."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    watch_br = compiled.branches_by_category["腕表"]
    bag_br = compiled.branches_by_category["箱包"]
    jwl_br = compiled.branches_by_category["首饰/饰品"]

    # 1. Jewelry color words (玫瑰金色/金色/银色) MUST NOT leak into metal or material=贵金属
    metal_cfg = jwl_br.effective_attrs_by_code["metal"]["parseConfig"]
    mat_cfg = jwl_br.effective_attrs_by_code["material"]["parseConfig"]
    assert apply_text_cleaners("玫瑰金", metal_cfg, span="玫瑰金色")["status"] == "missing"
    assert apply_text_cleaners("18K玫瑰金", metal_cfg, span="18K玫瑰金")["value"] == "18K玫瑰金"
    assert derive_coarse_category("玫瑰金色", mat_cfg) is None
    assert derive_coarse_category("金色", mat_cfg) is None
    assert derive_coarse_category("银色", mat_cfg) is None
    assert derive_coarse_category("18K玫瑰金", mat_cfg) == "贵金属"
    assert derive_coarse_category("925银", mat_cfg) == "银"
    assert apply_text_cleaners("玫瑰金色", mat_cfg, span="玫瑰金色")["status"] == "missing"
    assert apply_text_cleaners("金属", mat_cfg, span="金色金属")["value"] == "金属"

    # 2. Bag hardware_color requires hardware cue in span or field name
    hw_cfg = bag_br.effective_attrs_by_code["hardware_color"]["parseConfig"]
    assert apply_text_cleaners("金色", hw_cfg, span="铜金色", source_field="title")["status"] == "missing"
    assert apply_text_cleaners("金扣", hw_cfg, span="金扣", source_field="title")["value"] == "金色"
    assert apply_text_cleaners("金色", hw_cfg, span="金色", source_field="properties_map.五金颜色")["value"] == "金色"

    # 3. Model code preserves multi-block structured ALL-CAPS codes while rejecting lowercase text phrases
    mc_cfg = watch_br.effective_attrs_by_code["model_code"]["parseConfig"]
    assert parse_identifier_value("9000 A BC DE FG HIJ K L MN", mc_cfg, from_structured=True)["value"] == "9000 A BC DE FG HIJ K L MN"
    assert parse_identifier_value("100200 X9001 7007", mc_cfg, from_structured=True)["value"] == "100200 X9001 7007"
    assert parse_identifier_value("Classic satchel 21", mc_cfg, from_structured=False)["status"] == "missing"

    # 4. Watch functions rejects movement-type tokens
    fn_cfg = watch_br.effective_attrs_by_code["functions"]["parseConfig"]
    assert parse_multi_value_slot(
        ["石英", "日期显示", "计时", "自动机械"],
        fn_cfg,
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        explicit_other_tokens=compiled.explicit_other_tokens,
    ) == ["日期显示", "计时"]


def test_v4_zero_unconsumed_text_skips_9b() -> None:
    """When title only contains brand + model (already read from structured fields), skip 9B (T=0)."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    calls_seen: list[str] = []

    def _injector(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        sname = rf.get("name", "")
        calls_seen.append(sname)
        if sname == "v4_route_classification":
            return _json_completion_response(
                {
                    "saleObject": "太阳镜",
                    "evidence": "image",
                    "relation": "whole_product",
                    "category": "配饰",
                    "textImageConflict": False,
                    "confidence": "high",
                }
            )
        raise AssertionError(f"Unexpected 9B text call {sname} on brand+model-only record!")

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_injector))
    rec = {
        "recordId": "sparse_1",
        "sourceDataset": "std_sku_products",
        "item": {
            "category_name": "首饰",
            "parent_category_name": "饰品",
            "brand_name": "Miu Miu/缪缪",
            "model": "AB1001-2C3D-E0004",
            "title": "Miu Miu/缪缪 AB1001-2C3D-E0004",
            "sku_name": "AB1001-2C3D-E0004",
        },
        "images": [],
    }
    res = asyncio.run(run_single_v4(compiled=compiled, record=rec, model_client=client, allow_visual_routing=False))
    assert res["status"] == "ok"
    assert res["category"] == "配饰"
    assert res["calls"]["calls4b"] == 1
    assert res["calls"]["calls9bText"] == 0
    assert calls_seen == ["v4_route_classification"]
    assert res["attributes"]["brand"]["value"] == "缪缪"
    assert res["attributes"]["model_code"]["value"] == "AB1001-2C3D-E0004"
    assert res["attributes"]["accessory_style"]["status"] == "missing"


# ------------------------------------------------------------------------------
# 4. Strict Fault Handling (A11): 100% FAILED, Zero Swallowing / Auto-Repair / Retry
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fault_kind,expected_err_type",
    [
        ("timeout", "timeout"),
        ("http_500", "http_error"),
        ("http_503", "http_error"),
        ("http_400", "http_error"),
        ("bad_json", "json_parse_error"),
        ("fenced_json", "json_parse_error"),
        ("unescaped_quote_json", "json_parse_error"),
        ("truncation", "truncation"),
        ("missing_required_key", "schema_error"),
    ],
)
@pytest.mark.parametrize("stage", ["route", "text_extract"])
def test_v4_a11_strict_faults_never_swallowed_or_retried(
    fault_kind: str,
    expected_err_type: str,
    stage: str,
) -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    def _injector(body: dict[str, Any], _n: int) -> httpx.Response | Exception:
        if fault_kind == "timeout":
            return httpx.ReadTimeout("simulated timeout")
        if fault_kind == "http_500":
            return httpx.Response(500, text="internal server error")
        if fault_kind == "http_503":
            return httpx.Response(503, text="service unavailable")
        if fault_kind == "http_400":
            return httpx.Response(400, text="bad schema request")
        if fault_kind == "bad_json":
            return _json_completion_response({}, raw_content='{"broken": ')
        if fault_kind == "fenced_json":
            return _json_completion_response({}, raw_content='```json\n{"category": "腕表"}\n```')
        if fault_kind == "unescaped_quote_json":
            return _json_completion_response({}, raw_content='{"saleObject": "叫"腕表"的"}')
        if fault_kind == "truncation":
            return _json_completion_response({"category": "腕表"}, finish_reason="length")
        if fault_kind == "missing_required_key":
            return _json_completion_response({"unexpected_only": True})
        raise ValueError(fault_kind)

    transport = MockModelTransport(fault_injector=_injector)
    client = ModelClient(settings=_make_v4_settings(), transport=transport)

    if stage == "route":
        # Ambiguous record guaranteed to hit 4B routing
        rec = {
            "recordId": f"flt_{stage}_{fault_kind}",
            "sourceDataset": "std_sku_products",
            "item": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Aurelia AX1001"},
            "images": [],
        }
    else:
        # Unambiguous CPU-routed bag with unconsumed descriptive text guaranteed to hit 9B text extraction
        rec = {
            "recordId": f"flt_{stage}_{fault_kind}",
            "sourceDataset": "ahs_unmapped_sku_products",
            "item": {
                "category_name": "箱包",
                "brand_name": "Solstice/索尔",
                "title": "Solstice/索尔 黑色 尼龙 单肩包 BG2002",
            },
            "images": [],
        }

    res = asyncio.run(run_single_v4(compiled=compiled, record=rec, model_client=client, allow_visual_routing=False))
    # Strictly ONE upstream call: zero hidden retries on HTTP 400 or truncation!
    assert transport.call_count == 1
    assert res["status"] == "failed"
    assert res["category"] == "FAILED"
    assert res["failedStep"] == stage
    assert res["errorType"] == expected_err_type

    pred = result_to_prediction_record(res)
    assert pred["item_status"] == "FAILED"
    assert pred["category"] == "FAILED"
    assert pred["groups"] == {}
    assert validate_v4_prediction_record(pred) == []


# ------------------------------------------------------------------------------
# 5. Prediction Export & Review #1 Multi-Value Groups Contract
# ------------------------------------------------------------------------------


def test_v4_export_multivalue_groups_contract_and_validation(tmp_path: Path) -> None:
    item_res = {
        "recordId": "rec_mv_1",
        "status": "ok",
        "category": "腕表",
        "attributes": {
            "brand": {"status": "ok", "value": "劳力士"},
            "functions": {"status": "ok", "value": ["日期显示", "计时"], "multiValue": True},
            "movement_model": {"status": "missing", "value": None},
        },
        "groups": {
            "brand": {"groupId": "grp_rolex"},
            "functions": [
                {"value": "日期显示", "groupId": "grp_fn_date"},
                {"value": "计时", "groupId": "grp_fn_chrono"},
            ],
        },
    }

    pred_list = result_to_prediction_record(item_res, multi_group_format="list")
    assert pred_list["groups"]["functions"] == ["grp_fn_date", "grp_fn_chrono"]
    assert pred_list["attributes"]["movement_model"] == "MISSING"
    assert validate_v4_prediction_record(pred_list) == []

    pred_dict = result_to_prediction_record(item_res, multi_group_format="dict")
    assert pred_dict["groups"]["functions"] == {"日期显示": "grp_fn_date", "计时": "grp_fn_chrono"}
    assert validate_v4_prediction_record(pred_dict) == []

    # Validator MUST reject encoding multi-value groups as a single concatenated string!
    bad_rec = deepcopy(pred_list)
    bad_rec["groups"]["functions"] = "grp_fn_date|grp_fn_chrono"
    errs = validate_v4_prediction_record(bad_rec)
    assert any("single scalar string" in e for e in errs)

    # Export JSONL verifies exact 1-to-1 ID coverage
    out_jsonl = tmp_path / "preds.jsonl"
    rows = export_v4_predictions_jsonl([item_res], out_jsonl, expected_record_ids=["rec_mv_1"])
    assert len(rows) == 1
    with pytest.raises(ValueError, match="record_id set mismatch"):
        export_v4_predictions_jsonl([item_res], out_jsonl, expected_record_ids=["rec_mv_1", "missing_2"])


# ------------------------------------------------------------------------------
# 6. End-to-End V4 Offline Eval Mock -> Record -> Strict Replay
# ------------------------------------------------------------------------------


def test_v4_offline_eval_mock_record_and_strict_replay(tmp_path: Path) -> None:
    cassette = tmp_path / "v4_cassette.sqlite"
    pred_mock = tmp_path / "preds_mock.jsonl"
    pred_replay = tmp_path / "preds_replay.jsonl"
    records = [
        {
            "id": "r1",
            "datasetName": "xbiao_watch_products",
            "payload": {
                "title": "索尔星环W010.200.01.001.00",
                "brand_name": "Solstice/索尔",
                "series_name": "星环",
                "model": "W010.200.01.001.00",
                "sex": "女士",
                "case_diameter_raw": "38毫米",
                "case_material": "316L精钢",
                "dial_color": "黑色",
                "bracelet_material": "皮制",
                "functions": ["日期显示", "月相", "计时"],
            },
        },
        {
            "id": "r2",
            "datasetName": "lxa_market_products",
            "payload": {
                "category_name": "箱包",
                "brand_name": "Aurelia/奥瑞拉",
                "series_name": "Lumina",
                "material_name": "牛皮",
                "size_class_name": "中号",
                "size_length": "24.00",
                "size_width": "10.00",
                "size_height": "18.00",
                "title": "Aurelia/奥瑞拉 手提包 Lumina 粒面牛皮 中号 深红色 BG-3003",
            },
        },
        {
            "id": "r3",
            "datasetName": "std_sku_products",
            "payload": {
                "category_name": "首饰",
                "parent_category_name": "饰品",
                "brand_name": "Vesper/维斯珀",
                "model": "JW1001-2B3C-D0004",
                "title": "Vesper/维斯珀 JW1001-2B3C-D0004",
            },
        },
    ]

    rep_mock = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="mock",
            record_db_path=cassette,
            export_predictions_path=pred_mock,
            include_images=False,
        )
    )
    assert rep_mock["summary"]["succeededRecords"] == 3
    assert rep_mock["summary"]["failedRecords"] == 0

    rep_replay = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="replay",
            replay_db_path=cassette,
            export_predictions_path=pred_replay,
            include_images=False,
        )
    )
    assert rep_replay["summary"]["succeededRecords"] == 3
    assert pred_mock.read_text(encoding="utf-8") == pred_replay.read_text(encoding="utf-8")

    # Unrecorded item in strict replay mode raises ModelReplayMissError
    unseen = [
        {
            "id": "r_unseen",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "服装", "title": "PRADA SS22 黑色 长袖T恤 UJL159"},
        }
    ]
    with pytest.raises(ModelReplayMissError):
        asyncio.run(
            run_offline_eval_v4(
                records=unseen,
                mode="replay",
                replay_db_path=cassette,
                include_images=False,
            )
        )


# ------------------------------------------------------------------------------
# 7. Conventions & Rework Generalized Failure-Class Regression Tests
# ------------------------------------------------------------------------------


def test_v4_rework_routing_four_rules_and_positive_protection() -> None:
    """Verify all 4 A1 routing rules (scarf/shawl, bag strap/charm, clocks, cups/speakers) and modifier protection."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    cases = [
        # Rule 1: shawls/scarves misfiled under 服装 -> 配饰; garment modifiers stay 服装
        ("lxa_market_products", {"category_name": "服装", "title": "Burberry 休闲格纹 羊绒 披肩 女款 黑色 8029387"}, "配饰"),
        ("lxa_market_products", {"category_name": "服装", "title": "Aurelia FW20 围巾细节印花长袖披肩 女款 蓝色 AP1001"}, "配饰"),
        ("lxa_market_products", {"category_name": "服装", "title": "Solstice FW20 纯色围巾领连帽夹克外套 女款 黑色 AP1002"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Vesper FW20 披肩式套头卫衣 女款 米色 AP1003"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Vesper SS21 纯色休闲带丝巾单排扣长袖衬衫 女款 白色 AP1004"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Nordic FW20 衬里束腰中长款披肩领大衣 女款 深灰色 AP1005"}, "服装"),
        # Rule 2: bag straps, phone lanyards, keychains -> 配饰; bags with detachable straps stay 箱包
        ("ahs_unmapped_sku_products", {"category_name": "箱包", "title": "Aurelia 浮雕通勤 包肩带 牛皮 99*4 棕褐色"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "title": "Solstice/索尔 VOYAGE挂绳 LY1001"}, "配饰"),
        ("ahs_unmapped_sku_products", {"category_name": "箱包", "title": "Vesper 可调节可拆卸肩带 帆布拼牛皮革细节 公文包单肩斜挎手提包 灰色"}, "箱包"),
        ("lxa_market_products", {"category_name": "首饰", "title": "Caelum/凯伦 首饰挂件 铂金 钻石 CH1001"}, "首饰/饰品"),
        # Rule 3: table/air clocks -> 非主品类 even when filed under 腕表 with watch properties
        ("std_sku_products", {"category_name": "腕表", "title": "Nordic/诺迪 Pendule 空气钟系列 CLK1001", "properties_text": "表壳材质:黄铜；机芯类型:机械"}, "非主品类"),
        ("xbiao_watch_products", {"title": "索尔圆顶座钟CLK2002-01", "brand_name": "索尔", "case_material": "黄金"}, "非主品类"),
        # Rule 4: teacups / speakers filed under 配饰 -> 非主品类
        ("lxa_market_products", {"category_name": "配饰", "title": "Aurelia/奥瑞拉 茶杯 陶瓷 拼色 CUP1001"}, "非主品类"),
        ("lxa_market_products", {"category_name": "配饰", "title": "Vesper/维斯珀 音响 便携音箱 树脂 灰色 SPK1001"}, "非主品类"),
    ]
    for ds, payload, exp_cat in cases:
        binding = compiled.bindings_by_dataset.get(ds)
        rec = {"recordId": "r_route", "sourceDataset": ds, "item": payload, "images": []}
        ft, nkv, _ = extract_record_fields(rec, binding)
        res = route_cpu(compiled, rec, ft, nkv, binding)
        assert res["resolved"] is True, f"Expected CPU resolve for {payload['title']}, got {res}"
        assert res["category"] == exp_cat, f"Wrong category for {payload['title']}: {res['category']} != {exp_cat}"


def test_v4_rework_class1_series_cleaning_and_noise_rejection() -> None:
    """Verify conventions §6 series cleaning (-废弃, slash prefix, suffix strip, CJK brand strip, style reject)."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    ser_cfg = compiled.branches_by_category["配饰"].effective_attrs_by_code["series"]["parseConfig"]
    unks = compiled.unknown_sentinels

    assert apply_text_cleaners("单肩包/星云-废弃", ser_cfg, unknown_sentinels=unks)["value"] == "星云"
    assert apply_text_cleaners("24/24", ser_cfg, unknown_sentinels=unks)["value"] == "24/24"
    assert apply_text_cleaners("EXPLORER挂绳", ser_cfg, unknown_sentinels=unks)["value"] == "EXPLORER"
    assert apply_text_cleaners("1955", ser_cfg, unknown_sentinels=unks)["value"] == "1955"
    assert apply_text_cleaners("20C", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("2024", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("一字拖鞋", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("未知系列", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("通用系列", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("3000元以上戒指热销榜第10名", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
    # CJK brand prefix stripped cleanly (and sentinel after strip rejected), while Latin brand-named series stay intact
    assert apply_text_cleaners("百年灵暂无", ser_cfg, parent_values=["百年灵"], unknown_sentinels=unks)["status"] == "missing"
    assert apply_text_cleaners("法穆兰DOUBLE MYSTERY", ser_cfg, parent_values=["法兰克穆勒", "法穆兰"], unknown_sentinels=unks)["value"] == "DOUBLE MYSTERY"
    assert apply_text_cleaners("Piaget Heart", ser_cfg, parent_values=["伯爵", "Piaget"], unknown_sentinels=unks)["value"] == "Piaget Heart"
    assert apply_text_cleaners("LV & ME", ser_cfg, parent_values=["路易威登", "LV"], unknown_sentinels=unks)["value"] == "LV & ME"
    assert apply_text_cleaners("GUCCI x THE NORTH FACE", ser_cfg, parent_values=["古驰", "GUCCI"], unknown_sentinels=unks)["value"] == "GUCCI x THE NORTH FACE"


def test_v4_rework_class2_class3_class4_class5_class6_class7_class8() -> None:
    """End-to-end deterministic tests covering generalized failure classes 2 through 8."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    # --- Class 2 & 6: watch specific specs, bezel guard, buckle digits, movement_model Cal., narrative+title functions ---
    watch_br = compiled.branches_by_category["腕表"]
    bezel_cfg = watch_br.effective_attrs_by_code["bezel_material"]["parseConfig"]
    buckle_cfg = watch_br.effective_attrs_by_code["buckle_type"]["parseConfig"]
    mm_cfg = watch_br.effective_attrs_by_code["movement_model"]["parseConfig"]
    fn_cfg = watch_br.effective_attrs_by_code["functions"]["parseConfig"]

    assert apply_text_cleaners("18k白金镶钻", bezel_cfg)["value"] == "18k白金镶钻"
    assert apply_text_cleaners("双向棘轮式旋转", bezel_cfg)["status"] == "missing"
    assert apply_text_cleaners("折叠扣，蚝式摺扣配5毫米易调链节伸展系统", buckle_cfg)["value"] == "折叠扣,蚝式摺扣配5毫米易调链节伸展系统"
    assert parse_identifier_value("Cal.2235", mm_cfg, from_structured=True)["value"] == "2235"
    assert parse_identifier_value("Caliber 12.1", mm_cfg, from_structured=True)["value"] == "12.1"
    assert parse_identifier_value("自动机械 Cal.01", mm_cfg, from_structured=True)["value"] == "01"
    assert parse_identifier_value("自动机械", mm_cfg, from_structured=True)["status"] == "missing"
    fns = parse_multi_value_slot(
        ["日期显示", "能量耗尽提示功能；中央秒针附掣停装置；指针涂覆夜光物料在暗处清晰读时"],
        fn_cfg,
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        explicit_other_tokens=compiled.explicit_other_tokens,
    )
    assert set(fns) >= {"日期显示", "低电量提示", "停秒", "夜光"}

    # --- Class 3: jewelry electroplating/color disambiguation vs real precious metal ---
    jwl_br = compiled.branches_by_category["首饰/饰品"]
    metal_cfg = jwl_br.effective_attrs_by_code["metal"]["parseConfig"]
    jmat_cfg = jwl_br.effective_attrs_by_code["material"]["parseConfig"]
    assert apply_text_cleaners("镀玫瑰金", metal_cfg, span="镀玫瑰金")["status"] == "missing"
    assert apply_text_cleaners("玫瑰金色", metal_cfg, span="玫瑰金色")["status"] == "missing"
    assert apply_text_cleaners("镀金黄铜", metal_cfg, span="镀金黄铜")["status"] == "missing"
    assert apply_text_cleaners("18K玫瑰金", metal_cfg, span="18K玫瑰金")["value"] == "18K玫瑰金"
    assert derive_coarse_category("镀玫瑰金", jmat_cfg) is None
    assert derive_coarse_category("镀金黄铜", jmat_cfg) is None
    assert derive_coarse_category("18K玫瑰金", jmat_cfg) == "贵金属"
    assert derive_coarse_category("925银", jmat_cfg) == "银"

    # --- Class 4: model_code trailing F strip, style+size reject, space-segment extension ---
    mc_cfg = compiled.branches_by_category["箱包"].effective_attrs_by_code["model_code"]["parseConfig"]
    assert parse_identifier_value("AB102030 F", mc_cfg, from_structured=False)["value"] == "AB102030"
    assert parse_identifier_value("Lumina 25", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("20Bag 20B", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("30 Avenue", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("XX 25", mc_cfg, from_structured=False)["status"] == "missing"

    # --- Class 5: hard params (source axis order, mixed fractions, strap-length exclusion, unitless rejection) ---
    dim_cfg = compiled.branches_by_category["箱包"].effective_attrs_by_code["dimensions_cm"]["parseConfig"]
    assert parse_decimal_measure("长25cm宽10cm高15cm", dim_cfg)["value"] == "25×10×15cm"
    assert parse_decimal_measure("长 9 1/4 英寸 x 高 5 英寸 x 宽 3 1/4 英寸", dim_cfg)["value"] == "9.25×5×3.25英寸"
    assert parse_decimal_measure("高 105 毫米 x 宽 70 毫米", dim_cfg)["value"] == "10.5×7cm"
    assert parse_decimal_measure("长25cm 宽10cm 高15cm 肩带长50cm", dim_cfg)["value"] == "25×10×15cm"
    assert parse_decimal_measure("底长30", dim_cfg)["status"] == "missing"

    ring_cfg = jwl_br.effective_attrs_by_code["ring_or_size"]["parseConfig"]
    assert parse_pattern_value("45", ring_cfg, span="45cm")["value"] == "45cm"
    assert parse_pattern_value("18", ring_cfg, span="18in")["value"] == "18in"
    assert parse_pattern_value("12", ring_cfg, span="12号")["value"] == "12号"
    assert parse_pattern_value("F", ring_cfg, span="F", source_field="title")["status"] == "missing"
    assert parse_pattern_value("F", ring_cfg, span="F", source_field="properties_map.大小")["value"] == "均码"

    # --- End-to-end 9B audit checks: unit hallucination blocked, span-first canonicalization, fallback scan, apparel guards ---
    def _mock_9b_injector(body: dict[str, Any], _n: int) -> httpx.Response:
        user_txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "风衣" in user_txt:
            return _json_completion_response(
                {
                    "series": {"source_field": "", "span": "", "value": None},
                    "model_code": {"source_field": "title", "span": "10203040", "value": "10203040"},
                    "color": {"source_field": "title", "span": "卡其色", "value": "米色"},
                    "material": {"source_field": "material_name", "span": "丝", "value": "桑蚕丝"},
                    "apparel_style": {"source_field": "title", "span": "风衣", "value": "外套"},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                    "season": {"source_field": "title", "span": "SS20", "value": "SS20"},
                }
            )
        if "连裤袜" in user_txt:
            return _json_completion_response(
                {
                    "series": {"source_field": "", "span": "", "value": None},
                    "model_code": {"source_field": "title", "span": "AB1002", "value": "AB1002"},
                    "color": {"source_field": "title", "span": "肉色", "value": "米色"},
                    "material": {"source_field": "title", "span": "连裤袜", "value": "连裤袜"},
                    "apparel_style": {"source_field": "title", "span": "连裤袜", "value": "连体裤"},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                    "season": {"source_field": "title", "span": "SS20", "value": "SS20"},
                }
            )
        if "K100200Z A9" in user_txt:
            return _json_completion_response(
                {
                    "series": {"source_field": "", "span": "", "value": None},
                    "model_code": {"source_field": "title", "span": "K100200Z", "value": "K100200Z"},
                    "color": {"source_field": "title", "span": "黑棕", "value": "棕色"},
                    "material": {"source_field": "", "span": "", "value": None},
                    "shoe_style": {"source_field": "", "span": "", "value": None},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                }
            )
        # Bag with unitless "28*21" where 9B tries to hallucinate "cm", plus Totem name guard
        return _json_completion_response(
            {
                "series": {"source_field": "", "span": "", "value": None},
                "model_code": {"source_field": "title", "span": "112233XYZAB", "value": "112233XYZAB"},
                "color": {"source_field": "title", "span": "黑色", "value": "黑色"},
                "material": {"source_field": "title", "span": "牛皮", "value": "牛皮"},
                "bag_style": {"source_field": "", "span": "", "value": None},
                "size_class": {"source_field": "title", "span": "25", "value": "25"},
                "dimensions_cm": {"source_field": "title", "span": "28*21", "value": "28×21cm"},
                "hardware_color": {"source_field": "", "span": "", "value": None},
                "season_year": {"source_field": "", "span": "", "value": None},
            }
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_mock_9b_injector))

    # 1. Apparel: 风衣->大衣 override + blocked 丝->桑蚕丝 hallucination!
    r_app1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "app_1",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "服装", "brand_name": "Aurelia", "material_name": "丝", "title": "Aurelia SS20 长款纯色风衣 女款 卡其色 10203040"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app1["attributes"]["apparel_style"]["value"] == "大衣"
    assert r_app1["attributes"]["material"]["value"] == "丝"

    # 2. Apparel: 连裤袜->袜子 override + style-word material rejected!
    r_app2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "app_2",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "服装", "brand_name": "Solstice", "title": "Solstice SS20 满印花连裤袜 女款 肉色 AB1002"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app2["attributes"]["apparel_style"]["value"] == "袜子"
    assert r_app2["attributes"]["material"]["status"] == "missing"

    # 3. Shoes: space-separated model_code extension + fallback shoe_style scan + 黑棕->拼色
    r_shoe = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "shoe_1",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "鞋靴", "brand_name": "Vesper", "series_name": "高跟鞋", "title": "Vesper 高跟凉鞋 女款 黑棕 K100200Z A9"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_shoe["attributes"]["model_code"]["value"] == "K100200Z A9"
    assert r_shoe["attributes"]["shoe_style"]["value"] == "凉鞋"
    assert r_shoe["attributes"]["color"]["value"] == "拼色"
    assert r_shoe["attributes"]["series"]["status"] == "missing"

    # 4. Bag: unitless dimensions hallucination blocked, bare size_class blocked, Totem never matches tote!
    r_bag = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "bag_1",
                "sourceDataset": "ahs_unmapped_sku_products",
                "item": {"category_name": "箱包", "brand_name": "Nordic", "title": "Nordic Totem 25 28*21 黑色 牛皮 手提包 112233XYZAB"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_bag["attributes"]["dimensions_cm"]["status"] == "missing"
    assert r_bag["attributes"]["size_class"]["status"] == "missing"
    assert r_bag["attributes"]["bag_style"]["value"] == "手提包"


# =============================================================================
# M1 Second Rework Synthetic Tests — 6 Generalized Failure Causes (v3.0.4)
# =============================================================================


def _mock_branch_9b(body: dict[str, Any], overrides: dict[str, Any]) -> httpx.Response:
    rf = body.get("response_format") or {}
    props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
    payload: dict[str, Any] = {}
    for code, spec in props.items():
        if code in overrides:
            payload[code] = overrides[code]
        else:
            s_props = (spec.get("properties") or {}) if isinstance(spec, dict) else {}
            if "values" in s_props:
                payload[code] = {"source_field": "", "span": "", "values": []}
            else:
                payload[code] = {"source_field": "", "span": "", "value": None}
    return _json_completion_response(payload)


def test_v4_cause1_public_lexicon_v304_normalization_r4_r64_open_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cause 1: Single-source v3.0.4 public lexicon normalization, R9.1, R4.2/R4.3, R6.4 brand scope, open values, OOV abstain."""
    from product_intel.v4_lexicon import load_v4_public_lexicon

    lex_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir)
    expected_version = json.loads((lex_dir / "manifest.json").read_text(encoding="utf-8")).get("version")
    assert bundle["digests"].get("lexiconVersion") == expected_version
    assert bundle["digests"].get("lexiconManifestSha256")
    compiled = compile_v4_bundle(bundle)
    assert compiled.lexicon is not None
    assert compiled.lexicon.version == expected_version

    # Configurable via env var PRODUCT_INTEL_V4_LEXICON_DIR
    monkeypatch.setenv("PRODUCT_INTEL_V4_LEXICON_DIR", str(lex_dir))
    env_lex = load_v4_public_lexicon()
    assert env_lex is not None and env_lex.version == expected_version

    # R9.1 normalization + trad->simp + TM sentinel + placeholders
    assert compiled.lexicon.normalize("１８Ｋ　白金，鑲鑽！") == compiled.lexicon.normalize("18K白金,镶钻!")
    assert compiled.lexicon.is_placeholder("未知系列")
    assert compiled.lexicon.is_placeholder("字段待删")
    assert compiled.lexicon.is_placeholder("0.00")

    # R4.2 descriptive watch phrases -> exact official concepts (never raw descriptive strings!)
    w_br = compiled.branches_by_category["腕表"]
    case_pol = w_br.effective_attrs_by_code["case_material"]["parseConfig"]["lexiconResolvePolicy"]
    crys_pol = w_br.effective_attrs_by_code["crystal_material"]["parseConfig"]["lexiconResolvePolicy"]
    bkl_pol = w_br.effective_attrs_by_code["buckle_type"]["parseConfig"]["lexiconResolvePolicy"]

    h_case_dia = compiled.lexicon.resolve_phrase("case_material", "18k玫瑰金表壳，镶嵌36颗钻石约0.45克拉", category="腕表", policy=case_pol)
    assert h_case_dia.matched and h_case_dia.canonical_label == "18K玫瑰金镶钻"
    h_case_pvd = compiled.lexicon.resolve_phrase("case_material", "精钢镀金 PVD涂层", category="腕表", policy=case_pol)
    assert h_case_pvd.matched and h_case_pvd.canonical_label == "精钢镀金"
    h_crys = compiled.lexicon.resolve_phrase("crystal_material", "防反光凸透式蓝宝石水晶玻璃，凸透镜放大日历窗", category="腕表", policy=crys_pol)
    assert h_crys.matched and h_crys.canonical_label == "防眩蓝宝石水晶玻璃"
    h_bkl = compiled.lexicon.resolve_phrase("buckle_type", "三折式按压折叠表扣", category="腕表", policy=bkl_pol)
    assert h_bkl.matched and h_bkl.canonical_label in ("按压式折叠扣", "三折叠扣")

    # R4.2 multi-material: unordered takes first-listed, part-labeled takes primary/outer, percent-blend takes max share
    mat_pol = compiled.branches_by_category["箱包"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    app_mat_pol = compiled.branches_by_category["服装"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    assert compiled.lexicon.resolve_phrase("material", "涂层帆布拼小牛皮", category="箱包", policy=mat_pol).canonical_label == "涂层帆布"
    assert compiled.lexicon.resolve_phrase("material", "外层：小牛皮；内衬：织物", category="箱包", policy=mat_pol).canonical_label == "小牛皮"
    assert compiled.lexicon.resolve_phrase("material", "小羊皮鞋面 / 橡胶鞋底", category="鞋靴", policy=mat_pol).canonical_label == "小羊皮"
    assert compiled.lexicon.resolve_phrase("material", "65%棉 35%涤纶", category="服装", policy=app_mat_pol).canonical_label == "棉"
    assert compiled.lexicon.resolve_phrase("material", "30%尼龙 70%羊毛", category="服装", policy=app_mat_pol).canonical_label == "羊毛"
    assert compiled.lexicon.resolve_phrase("material", "羊毛/羊绒混纺", category="服装", policy=app_mat_pol).canonical_label == "羊毛"

    # R6.4 brand-scoped restricted series ("Rose" requires Piaget, rejected without or for unrelated brand)
    h_rose_no_brand = compiled.lexicon.lookup("series", "Rose", category="首饰/饰品", brand_concept_id=None)
    assert not h_rose_no_brand.matched
    h_rose_wrong = compiled.lexicon.lookup("series", "Rose", category="首饰/饰品", brand_concept_id="brand_cartier")
    assert not h_rose_wrong.matched
    h_rose_piaget = compiled.lexicon.lookup("series", "Rose", category="首饰/饰品", brand_concept_id="brand_piaget")
    assert h_rose_piaget.matched and h_rose_piaget.canonical_label == "ROSE"

    # End-to-end: traditional Chinese watch + OOV abstention + jewelry R4.3 metal vs material + open values
    def _mock_c1(body: dict[str, Any], _n: int) -> httpx.Response:
        txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "江詩丹頓" in txt:
            return _mock_branch_9b(
                body,
                {
                    "series": {"source_field": "title", "span": "縱橫四海", "value": "縱橫四海"},
                    "model_code": {"source_field": "model", "span": "MOD-4500/110A", "value": "MOD-4500/110A"},
                    "case_material": {"source_field": "case_material", "span": "精鋼錶殼", "value": "完全不存在的外星材质XYZ"},
                    "buckle_type": {"source_field": "buckle_type", "span": "摺叠扣", "value": "摺叠扣"},
                    "dial_color": {"source_field": "title", "span": "藍盤", "value": "蓝色"},
                    "movement_model": {"source_field": "title", "span": "41毫米", "value": "41毫米"},
                },
            )
        if "镀玫瑰金" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "玫瑰金", "value": "玫瑰金色"},
                    "material": {"source_field": "title", "span": "镀玫瑰金黄铜", "value": "镀玫瑰金"},
                    "metal": {"source_field": "title", "span": "镀玫瑰金", "value": "镀玫瑰金"},
                    "jewelry_style": {"source_field": "title", "span": "手镯", "value": "手镯"},
                },
            )
        return _mock_branch_9b(
            body,
            {
                "model_code": {"source_field": "title", "span": "25.5x15.5x6.5cm", "value": "25.5x15.5x6.5cm"},
                "color": {"source_field": "title", "span": "黑色", "value": "黑色"},
                "material": {"source_field": "title", "span": "神秘合成物ZZZ", "value": "神秘合成物ZZZ"},
                "bag_style": {"source_field": "title", "span": "手提包", "value": "手提包"},
            },
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_mock_c1))

    # Traditional Chinese watch: brand folded to Vacheron Constantin, OOV case_material reverts to valid structured 精钢, 41mm rejected as movement_model
    r_trad = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c1_trad",
                "sourceDataset": "xbiao_watch_products",
                "item": {
                    "brand_name": "江詩丹頓",
                    "series_name": "縱橫四海",
                    "model": "MOD-4500/110A",
                    "case_material": "精鋼",
                    "buckle_type": "摺叠扣",
                    "movement_model": "Cal.5",
                    "title": "江詩丹頓 縱橫四海 藍盤 精鋼錶殼 摺叠扣 41毫米",
                },
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_trad["attributes"]["brand"]["conceptId"] == "brand_vacheron_constantin"
    assert r_trad["attributes"]["series"]["value"] == "纵横四海"
    assert r_trad["attributes"]["case_material"]["value"] == "精钢"
    assert r_trad["attributes"]["buckle_type"]["value"] == "折叠扣"
    assert r_trad["attributes"]["movement_model"]["value"] == "5"

    # R4.3 plating must NOT enter jewelry.metal
    r_jwl_pl = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c1_jwl_pl",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "首饰", "brand_name": "HERMES", "title": "HERMES 镀玫瑰金黄铜 手镯 女款"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_jwl_pl["attributes"]["metal"]["status"] == "missing"
    assert r_jwl_pl["attributes"]["material"]["value"] == "镀玫瑰金"

    # Dimension string rejected as model_code; OOV material abstains as MISSING (never leaks raw string)
    r_oov = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c1_oov",
                "sourceDataset": "ahs_unmapped_sku_products",
                "item": {"category_name": "箱包", "brand_name": "GUCCI", "title": "GUCCI 黑色 手提包 25.5x15.5x6.5cm 神秘合成物ZZZ"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_oov["attributes"]["model_code"]["status"] == "missing"
    assert r_oov["attributes"]["material"]["status"] == "missing"


def test_v4_cause2_r12_category_routing_and_4b_saleobject_postcheck() -> None:
    """Cause 2: R1.2 physical sale-object routing across all 6 target categories + 非主品类 + 4B saleObject post-check."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    cpu_cases = [
        # 非主品类 even under misclassified source categories
        ("腕表", "Solstice 空气钟 镀金座钟", "非主品类"),
        ("腕表", "Vesper 原装空表盒 绿盒", "非主品类"),
        ("首饰", "Aurelia 独立出售 空首饰盒 戒指盒", "非主品类"),
        ("箱包", "Nordic 原装防尘袋 棉布保护袋", "非主品类"),
        ("箱包", "Vesper 格纹 眼镜盒 墨镜盒", "非主品类"),
        ("箱包", "Aurelia 小牛皮 眼镜包", "非主品类"),
        ("箱包", "Caelum 小牛皮 笔袋 文具袋", "非主品类"),
        ("箱包", "Aurelia 记事本封套 笔记本套", "非主品类"),
        ("箱包", "Vesper 旅行香水盒 100ml", "非主品类"),
        ("其他", "瓷器 茶杯 茶具套装", "非主品类"),
        # 配饰 overriding 首饰/箱包/服装
        ("首饰", "Aurelia 丝巾扣 围巾环 金色", "配饰"),
        ("服装", "Aurelia 90cm 真丝丝巾 方巾", "配饰"),
        ("服装", "Vesper 羊绒围巾 披肩", "配饰"),
        ("首饰", "Solstice 太阳镜 墨镜 黑色", "配饰"),
        ("箱包", "Aurelia 真皮腰带 皮带", "配饰"),
        ("服装", "Nordic 尼龙 渔夫帽 帽子", "配饰"),
        ("服装", "Aurelia 真丝领带 男款", "配饰"),
        ("服装", "Vesper 羊绒手套 女款", "配饰"),
        ("首饰", "Caelum 钢笔 墨水笔", "配饰"),
        ("箱包", "Aurelia 皮革 包挂件", "配饰"),
        ("首饰", "Vesper 金属 钥匙扣 钥匙圈", "配饰"),
        ("箱包", "Solstice 刺绣 包肩带 宽肩带", "配饰"),
        ("箱包", "Nordic 尼龙 手机挂绳", "配饰"),
        # 腕表: pocket watch + whole watch ending in 帆布表带
        ("首饰", "Caelum 18K黄金 猎壳怀表 手动机械", "腕表"),
        ("腕表", "索尔 远航深潜器 WT-5000-1110 自动机械精钢灰盘帆布表带", "腕表"),
        # 服装: socks, tights, camisole, apparel suit
        ("配饰", "Aurelia 提花 中筒袜 袜子", "服装"),
        ("配饰", "Solstice 满印花 连裤袜 女款", "服装"),
        ("配饰", "Nordic 针织 吊带背心 女款", "服装"),
        ("配饰", "Aurelia 提花 运动服套装 男款", "服装"),
        # 箱包: suitcase & hard trunk
        ("配饰", "Nordic 银色 铝镁合金 拉杆箱 26寸", "箱包"),
        ("配饰", "Vesper 硬质收纳箱 旅行箱", "箱包"),
        # 首饰/饰品: brooch filed under apparel
        ("服装", "Aurelia 水钻 西装胸针 金色", "首饰/饰品"),
    ]
    binding_lxa = compiled.bindings_by_dataset["lxa_market_products"]
    for src_cat, title, expected_cat in cpu_cases:
        rec = {"recordId": f"r12_{title[:8]}", "sourceDataset": "lxa_market_products", "item": {"category_name": src_cat, "title": title}, "images": []}
        ft, kv, _ = extract_record_fields(rec, binding_lxa)
        out = route_cpu(compiled, rec, ft, kv, binding_lxa)
        assert out["resolved"], f"Expected CPU resolution for {src_cat} / {title}, got {out}"
        assert out["category"] == expected_cat, f"For {src_cat}/{title}: expected {expected_cat}, got {out['category']}"

    # 4B deterministic CPU post-verification corrects misclassified 4B category using 4B's own saleObject
    def _faulty_4b(body: dict[str, Any], _n: int) -> httpx.Response:
        txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "眼镜盒" in txt:
            return _json_completion_response(
                {
                    "category": "箱包",
                    "saleObject": "眼镜盒",
                    "evidence": "便携收纳盒 眼镜盒",
                    "relation": "standalone_part_or_container",
                    "confidence": "high",
                    "textImageConflict": False,
                }
            )
        if "丝巾扣" in txt:
            return _json_completion_response(
                {
                    "category": "首饰/饰品",
                    "saleObject": "丝巾扣",
                    "evidence": "丝巾扣",
                    "relation": "whole_product",
                    "confidence": "high",
                    "textImageConflict": False,
                }
            )
        return _json_completion_response(
            {
                "category": "非主品类",
                "saleObject": "摇表器",
                "evidence": "摇表器",
                "relation": "out_of_scope",
                "confidence": "high",
                "textImageConflict": False,
            }
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_faulty_4b))
    # Force escalation using a listing that hits alwaysEscalateSubstrings ("收纳盒") with saleObject="眼镜盒"
    r_post = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "r12_4b_fix", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "箱包", "title": "某品牌 便携收纳盒 眼镜盒"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_post["category"] == "非主品类"


def test_v4_cause3_part_isolation_and_r22_visual_whitelist() -> None:
    """Cause 3: R2.1 watch/bag part isolation + R2.2 visual whitelist & coarse-granularity schema validation."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    # 1. Validator rejects non-R2.2 imagePolicy and forbidden visual enum values
    base_bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)

    # Non-R2.2 attr with imagePolicy=on_missing -> rejected
    bad_wl = deepcopy(base_bundle)
    w_br = next(b for b in bad_wl["branches"] if b["routeCanonicalName"] == "腕表")
    bezel_a = next(a for a in w_br["attributes"] if a["code"] == "bezel_material")
    bezel_a["imagePolicy"] = "on_missing"
    with pytest.raises(V4ProfileValidationError, match="R2.2"):
        validate_v4_bundle(bad_wl)

    # dial_color visual enum containing 贝母 -> rejected
    bad_dial = deepcopy(base_bundle)
    w_br2 = next(b for b in bad_dial["branches"] if b["routeCanonicalName"] == "腕表")
    dial_a = next(a for a in w_br2["attributes"] if a["code"] == "dial_color")
    dial_a["imageConfig"]["visualSchema"]["properties"]["primaryHue"]["enum"].append("贝母")
    with pytest.raises(V4ProfileValidationError, match="not in public lexicon"):
        validate_v4_bundle(bad_dial)

    # gemstone visual enum containing 有镶嵌 (OOV) -> rejected
    bad_gem = deepcopy(base_bundle)
    j_br = next(b for b in bad_gem["branches"] if b["routeCanonicalName"] == "首饰/饰品")
    gem_a = next(a for a in j_br["attributes"] if a["code"] == "gemstone")
    gem_vf = str(gem_a["imageConfig"]["valueField"])
    gem_a["imageConfig"]["visualSchema"]["properties"][gem_vf]["enum"].append("有镶嵌")
    with pytest.raises(V4ProfileValidationError, match="not in public lexicon"):
        validate_v4_bundle(bad_gem)

    # 2. End-to-end R2.1 part isolation: 9B attempts to copy case_material to bezel/strap & bag color to hardware_color -> BLOCKED!
    def _leaky_9b(body: dict[str, Any], _n: int) -> httpx.Response:
        txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "怀表" in txt:
            return _mock_branch_9b(
                body,
                {
                    "case_material": {"source_field": "title", "span": "18K黄金", "value": "18K黄金"},
                    "bezel_material": {"source_field": "title", "span": "18K黄金", "value": "18K黄金"},
                    "strap_material": {"source_field": "title", "span": "18K黄金", "value": "18K黄金"},
                },
            )
        if "腕表" in txt:
            return _mock_branch_9b(
                body,
                {
                    "case_material": {"source_field": "title", "span": "精钢表壳", "value": "精钢"},
                    "bezel_material": {"source_field": "title", "span": "精钢表壳", "value": "精钢"},
                    "strap_material": {"source_field": "title", "span": "精钢表壳", "value": "精钢"},
                },
            )
        return _mock_branch_9b(
            body,
            {
                "color": {"source_field": "title", "span": "黑色", "value": "黑色"},
                "material": {"source_field": "title", "span": "小牛皮", "value": "小牛皮"},
                "bag_style": {"source_field": "title", "span": "斜挎包", "value": "斜挎包"},
                "hardware_color": {"source_field": "title", "span": "黑色", "value": "黑色"},
            },
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_leaky_9b))

    r_watch = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c3_watch_iso",
                "sourceDataset": "xbiao_watch_products",
                "item": {"brand_name": "欧米茄", "title": "欧米茄 海马300 精钢表壳 42mm 自动机械腕表"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_watch["attributes"]["case_material"]["value"] == "精钢"
    assert r_watch["attributes"]["bezel_material"]["status"] == "missing"
    assert r_watch["attributes"]["strap_material"]["status"] == "missing"

    r_pocket = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c3_pocket",
                "sourceDataset": "std_sku_products",
                "item": {"category_name": "腕表", "brand_name": "百达翡丽", "title": "百达翡丽 18K黄金 猎壳怀表 手动机械"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_pocket["attributes"]["case_material"]["value"] == "18K黄金"
    assert r_pocket["attributes"]["strap_material"]["status"] == "missing"

    r_bag_hw = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c3_bag_hw",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "箱包", "brand_name": "CELINE", "title": "CELINE 黑色 小牛皮 斜挎包"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_bag_hw["attributes"]["color"]["value"] == "黑色"
    assert r_bag_hw["attributes"]["hardware_color"]["status"] == "missing"


def test_v4_cause4_series_rules_prefix_strip_guards_and_conflict() -> None:
    """Cause 4: R6.1-R6.4 series noise rejection, brand prefix strip + protection guards, longer match, and conflict -> 无法判定."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport())

    cases = [
        # (dataset, item, expected_status, expected_value)
        ("lxa_market_products", {"category_name": "首饰", "brand_name": "Tiffany & Co./蒂芙尼", "series_name": "TIFFANY SOLESTE", "title": "Tiffany & Co. TIFFANY SOLESTE 18K白金 戒指"}, "ok", "Soleste"),
        ("lxa_market_products", {"category_name": "首饰", "brand_name": "Tiffany & Co./蒂芙尼", "series_name": "Tiffany T", "title": "Tiffany & Co. Tiffany T 18K玫瑰金 手镯"}, "ok", "TIFFANY T"),
        ("lxa_market_products", {"category_name": "鞋靴", "brand_name": "LOUIS VUITTON/路易威登", "series_name": "LV Trainer", "title": "LOUIS VUITTON LV Trainer 白色 小牛皮 板鞋"}, "ok", "Trainer"),
        ("lxa_market_products", {"category_name": "箱包", "brand_name": "GUCCI/古驰", "series_name": "Marmont", "title": "GUCCI GG Marmont 黑色 小牛皮 斜挎包"}, "ok", "GG Marmont"),
        ("lxa_market_products", {"category_name": "首饰", "brand_name": "BVLGARI/宝格丽", "series_name": "BVLGARI BVLGARI", "title": "BVLGARI BVLGARI 18K黄金 项链"}, "ok", "BVLGARI BVLGARI"),
        # Pure category word / placeholder / brand-only / long description -> MISSING
        ("lxa_market_products", {"category_name": "箱包", "brand_name": "GUCCI/古驰", "series_name": "手提包", "title": "GUCCI 黑色 小牛皮 手提包"}, "missing", None),
        ("lxa_market_products", {"category_name": "箱包", "brand_name": "CHANEL/香奈儿", "series_name": "香奈儿", "title": "CHANEL 黑色 羊皮 单肩包"}, "missing", None),
        ("lxa_market_products", {"category_name": "服装", "brand_name": "DIOR/迪奥", "series_name": "纯色修身长袖连衣裙", "title": "DIOR 黑色 真丝 连衣裙"}, "missing", None),
        # Title vs structured two distinct series -> unverifiable (无法判定)
        ("xbiao_watch_products", {"brand_name": "浪琴", "series_name": "名匠", "title": "浪琴 康卡斯系列 自动机械 男表"}, "unverifiable", None),
    ]
    for idx, (ds, item, exp_status, exp_val) in enumerate(cases):
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": f"c4_{idx}", "sourceDataset": ds, "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        ser = res["attributes"]["series"]
        assert ser["status"] == exp_status, f"Case {idx} ({item.get('series_name')}): expected {exp_status}, got {ser}"
        if exp_status == "ok":
            assert ser["value"] == exp_val
        elif exp_status == "unverifiable":
            assert ser.get("unverifiableLabel") == "无法判定"
            pred_default = result_to_prediction_record(res)
            assert pred_default["attributes"]["series"] == "MISSING"
            pred_lit = result_to_prediction_record(res, export_unverifiable_as="无法判定")
            assert pred_lit["attributes"]["series"] == "无法判定"


def test_v4_cause5_missing_vs_unverifiable_bare_numbers_and_r82_functions() -> None:
    """Cause 5: R3.1 slash-range -> unverifiable, R7.3 bare numbers rejected, R8.2 full-field watch functions."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    bag_br = compiled.branches_by_category["箱包"]
    dim_cfg = bag_br.effective_attrs_by_code["dimensions_cm"]["parseConfig"]
    sy_cfg = bag_br.effective_attrs_by_code["season_year"]["parseConfig"]

    # R3.1 slash double-value ranges -> unverifiable (never truncated!)
    r_dim_slash = parse_decimal_measure("28/34 x 18 cm", dim_cfg)
    assert r_dim_slash["status"] == "unverifiable"
    assert r_dim_slash.get("unverifiableLabel") == "无法判定"

    r_sy_slash = parse_pattern_value("2021/2022", sy_cfg, span="2021/2022")
    assert r_sy_slash["status"] == "unverifiable"
    assert r_sy_slash.get("unverifiableLabel") == "无法判定"

    # R7.3 unitless bare numbers -> MISSING for both dimensions_cm and size_class
    assert parse_decimal_measure("19", dim_cfg)["status"] == "missing"
    assert parse_decimal_measure("28*21", dim_cfg)["status"] == "missing"
    assert parse_decimal_measure("底长22", dim_cfg)["status"] == "missing"

    # End-to-end R8.2 full-field functions (raw_specs 表底/技术认证/时标类型 + 飞返/逆跳 split)
    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport())
    r_fn = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "c5_r82_fn",
                "sourceDataset": "xbiao_watch_products",
                "item": {
                    "brand_name": "欧米茄",
                    "series_name": "超霸",
                    "title": "欧米茄 超霸 计时 腕表",
                    "functions": "日期显示、飞返/逆跳",
                    "raw_specs": {"表底": "背透", "技术认证": "瑞士天文台认证", "时标类型": "夜光"},
                },
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    fn_vals = set(r_fn["attributes"]["functions"]["values"])
    assert {"日期显示", "飞返计时", "逆跳", "计时", "透底", "天文台认证", "夜光"} <= fn_vals


def test_v4_cause6_style_color_boundaries_and_2026_12_13_apparel_ruling() -> None:
    """Cause 6: R5.4 bag/shoe styles, R5.1 colors, component-color isolation, jewelry text-first color, 2026-12-13 apparel ruling."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    def _mock_c6(body: dict[str, Any], _n: int) -> httpx.Response:
        txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "条纹拼色" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "拼色", "value": "拼色"},
                    "material": {"source_field": "title", "span": "羊绒", "value": "羊绒"},
                    "apparel_style": {"source_field": "title", "span": "羊绒衫", "value": "针织衫"},
                    "sex": {"source_field": "title", "span": "女", "value": "女"},
                },
            )
        if "经典格纹衬衫" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "格纹", "value": "拼色"},
                    "apparel_style": {"source_field": "title", "span": "衬衫", "value": "衬衫"},
                },
            )
        if "休闲鞋" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "白色", "value": "白色"},
                    "shoe_style": {"source_field": "title", "span": "休闲鞋", "value": "休闲鞋"},
                },
            )
        if "绿底运动鞋" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "绿底", "value": "绿色"},
                    "shoe_style": {"source_field": "title", "span": "运动鞋", "value": "运动鞋"},
                },
            )
        if "白色配绿色鞋底" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "白色", "value": "白色"},
                    "shoe_style": {"source_field": "title", "span": "运动板鞋", "value": "板鞋"},
                },
            )
        if "WOC" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "银色/银白色", "value": "银色"},
                    "bag_style": {"source_field": "title", "span": "WOC", "value": "手拿包"},
                },
            )
        if "斜挎" in txt:
            return _mock_branch_9b(
                body,
                {
                    "color": {"source_field": "title", "span": "黑色", "value": "黑色"},
                    "bag_style": {"source_field": "title", "span": "手提单肩斜挎包", "value": "手提包"},
                },
            )
        if "红宝石" in txt:
            return _mock_branch_9b(
                body,
                {
                    "metal": {"source_field": "title", "span": "18K金", "value": "18K金"},
                    "gemstone": {"source_field": "title", "span": "红宝石", "value": "红宝石"},
                    "jewelry_style": {"source_field": "title", "span": "戒指", "value": "戒指"},
                },
            )
        if "18K白金" in txt:
            return _mock_branch_9b(
                body,
                {
                    "metal": {"source_field": "title", "span": "18K白金", "value": "18K白金"},
                    "jewelry_style": {"source_field": "title", "span": "戒指", "value": "戒指"},
                },
            )
        return _mock_branch_9b(
            body,
            {
                "metal": {"source_field": "title", "span": "18K玫瑰金", "value": "18K玫瑰金"},
                "jewelry_style": {"source_field": "title", "span": "吊坠", "value": "吊坠"},
            },
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_mock_c6))

    # 1. 2026-12-13 ruling: apparel description says 拼色 + trailing color slot says single color 蓝色 -> 蓝色!
    r_app_trail = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_app_trail", "sourceDataset": "lxa_market_products", "item": {"category_name": "服装", "brand_name": "Aurelia", "title": "Aurelia 条纹拼色提花羊绒衫 女 蓝色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app_trail["attributes"]["color"]["value"] == "蓝色"

    # 2. Apparel true multicolor/plaid without trailing single color -> stays 拼色
    r_app_multi = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_app_multi", "sourceDataset": "lxa_market_products", "item": {"category_name": "服装", "brand_name": "BURBERRY", "title": "BURBERRY 经典格纹衬衫 男款 格纹 春夏"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app_multi["attributes"]["color"]["value"] == "拼色"

    # 3. Shoe: 休闲鞋 forbidden as shoe_style (-> MISSING)
    r_shoe_cas = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_shoe_cas", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "GUCCI", "title": "GUCCI 白色 牛皮 休闲鞋 男款"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_shoe_cas["attributes"]["shoe_style"]["status"] == "missing"

    # 4. Shoe component color: sole-only -> color=MISSING; white upper + green sole -> color=白色
    r_shoe_sole = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_shoe_sole", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "GUCCI", "title": "GUCCI 绿底运动鞋 女款"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_shoe_sole["attributes"]["color"]["status"] == "missing"

    r_shoe_w = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_shoe_w", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "LOUIS VUITTON", "title": "LOUIS VUITTON 运动板鞋 白色配绿色鞋底 小牛皮"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_shoe_w["attributes"]["color"]["value"] == "白色"
    assert r_shoe_w["attributes"]["shoe_style"]["value"] == "板鞋"

    # 5. Bag: 斜挎 overrides 手提 -> 斜挎包; WOC -> 手拿包; 银色/银白色 -> 银色
    r_bag_cb = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_bag_cb", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "CHANEL", "title": "CHANEL 黑色 金扣 手提单肩斜挎包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_bag_cb["attributes"]["bag_style"]["value"] == "斜挎包"
    assert r_bag_cb["attributes"]["color"]["value"] == "黑色"

    r_bag_woc = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_bag_woc", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Aurelia", "title": "Aurelia 银色/银白色 WOC 链条包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_bag_woc["attributes"]["bag_style"]["value"] == "手拿包"
    assert r_bag_woc["attributes"]["color"]["value"] == "银色"

    # 6. Jewelry text-first color from 玫瑰金/白金; metal derivation blocked when colored stone (红宝石) is present
    r_jwl_rg = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_jwl_rg", "sourceDataset": "lxa_market_products", "item": {"category_name": "首饰", "brand_name": "CARTIER", "title": "CARTIER 18K玫瑰金 心形吊坠"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_jwl_rg["attributes"]["color"]["value"] == "玫瑰金色"
    assert r_jwl_rg["attributes"]["material"]["value"] == "贵金属"

    r_jwl_wg = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_jwl_wg", "sourceDataset": "lxa_market_products", "item": {"category_name": "首饰", "brand_name": "CARTIER", "title": "CARTIER 18K白金 戒指"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_jwl_wg["attributes"]["color"]["value"] == "银色"
    assert r_jwl_wg["attributes"]["metal"]["value"] == "18K白金"

    r_jwl_ruby = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "c6_jwl_ruby", "sourceDataset": "lxa_market_products", "item": {"category_name": "首饰", "brand_name": "CARTIER", "title": "CARTIER 18K金 镶嵌红宝石 戒指"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_jwl_ruby["attributes"]["color"]["status"] == "missing"
    assert r_jwl_ruby["attributes"]["gemstone"]["value"] == "红宝石"


def test_v4_end_to_end_attr_eval_scorer_a1_a5_zero_oov() -> None:
    """End-to-end verification through tools/attr_eval/score.py: A1/A2/A4 pass, 0 pending_review, 0 A5 leakage."""
    from tools.attr_eval.lexicon import load_lexicon
    from tools.attr_eval.schema import GoldRecord, GoldSlot, validate_prediction_record
    from tools.attr_eval.score import evaluate_suite

    lex_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    lex = load_lexicon(lex_dir)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))
    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport())

    def _slot(attr: str, val: Any, cat: str, brand_cid: str | None = None, ev: str = "text") -> GoldSlot:
        if isinstance(val, list):
            cids = tuple(lex.lookup(attr, x, category=cat).concept_id for x in val)
            assert all(cids)
            return GoldSlot(status="value", concept_ids=cids, evidence_type=ev)
        lr = lex.lookup(attr, val, category=cat, brand_concept_id=brand_cid)
        assert lr.matched and lr.concept_id, f"Gold lookup failed: {cat}.{attr}={val!r}"
        return GoldSlot(status="value", concept_id=lr.concept_id, evidence_type=ev, canonical_value=str(val) if lr.is_open_value else None)

    suite_defs = [
        (
            {"recordId": "e2e_hn_1", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "title": "路易威登 原装防尘袋 眼镜盒"}, "images": []},
            GoldRecord(record_id="e2e_hn_1", role="hard_negative", stratum="dev_hn", category_concept_id="cat_non_target", is_hard_negative=True, attributes={}),
        ),
        (
            {"recordId": "e2e_acc_1", "sourceDataset": "lxa_market_products", "item": {"category_name": "首饰", "brand_name": "HERMES/爱马仕", "title": "HERMES/爱马仕 Regate 丝巾扣 围巾环 金色 镀金"}, "images": []},
            GoldRecord(
                record_id="e2e_acc_1",
                role="positive",
                stratum="配饰",
                category_concept_id="cat_accessory",
                attributes={
                    "brand": _slot("brand", "爱马仕", "配饰"),
                    "series": _slot("series", "Regate", "配饰", "brand_hermes"),
                    "color": _slot("color", "金色", "配饰"),
                    "material": _slot("material", "镀金", "配饰"),
                    "accessory_style": _slot("accessory_style", "丝巾扣", "配饰"),
                },
            ),
        ),
        (
            {
                "recordId": "e2e_watch_1",
                "sourceDataset": "xbiao_watch_products",
                "item": {
                    "brand_name": "ROLEX/劳力士",
                    "series_name": "潜航者型",
                    "model": "MOD-9001-01",
                    "sex": "男士",
                    "movement_type": "自动机械",
                    "movement_model": "Cal.9001",
                    "case_diameter_raw": "41mm",
                    "case_material": "904L精钢",
                    "bezel_material": "陶质外圈",
                    "crystal_material": "抗刮损蓝宝石水晶玻璃，凸透镜放大日历窗",
                    "dial_color": "黑色",
                    "dial_shape": "圆形",
                    "bracelet_material": "904L精钢",
                    "buckle_type": "折叠扣",
                    "water_resistance": "300米",
                    "power_reserve": "70小时",
                    "functions": "日期显示",
                    "title": "劳力士 潜航者型 MOD-9001-01 自动机械 男表",
                },
                "images": [],
            },
            GoldRecord(
                record_id="e2e_watch_1",
                role="positive",
                stratum="腕表",
                category_concept_id="cat_watch",
                attributes={
                    "brand": _slot("brand", "劳力士", "腕表"),
                    "series": _slot("series", "潜航者型", "腕表", "brand_rolex"),
                    "model_code": _slot("model_code", "MOD-9001-01", "腕表"),
                    "sex": _slot("sex", "男", "腕表"),
                    "movement_type": _slot("movement_type", "自动机械", "腕表"),
                    "movement_model": _slot("movement_model", "9001", "腕表"),
                    "case_diameter_mm": _slot("case_diameter_mm", "41mm", "腕表"),
                    "case_material": _slot("case_material", "904L精钢", "腕表"),
                    "bezel_material": _slot("bezel_material", "陶瓷", "腕表"),
                    "crystal_material": _slot("crystal_material", "抗刮损蓝宝石水晶玻璃", "腕表"),
                    "dial_color": _slot("dial_color", "黑色", "腕表"),
                    "dial_shape": _slot("dial_shape", "圆形", "腕表"),
                    "strap_material": _slot("strap_material", "904L精钢", "腕表"),
                    "buckle_type": _slot("buckle_type", "折叠扣", "腕表"),
                    "water_resistance": _slot("water_resistance", "300m", "腕表"),
                    "power_reserve": _slot("power_reserve", "70h", "腕表"),
                    "functions": _slot("functions", ["日期显示"], "腕表"),
                },
            ),
        ),
        (
            {
                "recordId": "e2e_jwl_1",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "首饰", "brand_name": "PIAGET/伯爵", "series_name": "PIAGET ROSE", "title": "PIAGET 伯爵 PIAGET ROSE 18K玫瑰金 钻石 戒指"},
                "images": [],
            },
            GoldRecord(
                record_id="e2e_jwl_1",
                role="positive",
                stratum="首饰/饰品",
                category_concept_id="cat_jewelry",
                attributes={
                    "brand": _slot("brand", "伯爵", "首饰/饰品"),
                    "series": _slot("series", "ROSE", "首饰/饰品", "brand_piaget"),
                    "color": _slot("color", "玫瑰金色", "首饰/饰品"),
                    "material": _slot("material", "贵金属", "首饰/饰品"),
                    "metal": _slot("metal", "18K玫瑰金", "首饰/饰品"),
                    "jewelry_style": _slot("jewelry_style", "戒指", "首饰/饰品"),
                    "gemstone": _slot("gemstone", "钻石", "首饰/饰品"),
                },
            ),
        ),
    ]

    pred_map = {}
    golds = []
    for rec, gold in suite_defs:
        res = asyncio.run(run_single_v4(compiled=compiled, record=rec, model_client=client, allow_visual_routing=False))
        pr = result_to_prediction_record(res)
        pred_map[rec["recordId"]] = validate_prediction_record(pr)
        golds.append(gold)

    report = evaluate_suite(lexicon=lex, gold_records=golds, predictions=pred_map, min_support=1)
    assert report["metrics"]["A1"]["status"] == "pass"
    assert report["metrics"]["A2"]["failed_cells"] == []
    assert report["metrics"]["A2"]["status"] in ("pass", "unverifiable")
    assert all(c["oov_errors"] == 0 for c in report["metrics"]["A2"]["cells"].values())
    assert report["metrics"]["A4"]["status"] == "pass"
    assert len(report.get("pending_review") or []) == 0
    assert sum(c["answered"] for c in report["metrics"]["A5"]["cells"].values()) == 0


def _make_empty_9b_transport() -> MockModelTransport:
    """Return a mock transport where 9B returns empty/null slots so CPU rules & fallbacks are tested strictly."""

    def _handler(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = body.get("response_format") or {}
        schema_name = str((rf.get("json_schema") or {}).get("name") or "")
        if schema_name == "v4_route_classification":
            payload = {
                "saleObject": "手提包",
                "evidence": "手提包",
                "relation": "whole_product",
                "category": "箱包",
                "textImageConflict": False,
                "confidence": "medium",
            }
        else:
            props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
            payload = {
                k: (
                    {"source_field": "", "span": "", "values": []}
                    if "values" in (v.get("properties") or {})
                    else {"source_field": "", "span": "", "value": None}
                )
                for k, v in props.items()
            }
        return httpx.Response(
            200,
            json={
                "id": "cmpl_empty_9b",
                "object": "chat.completion",
                "model": "mock-9b",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    return MockModelTransport(fault_injector=_handler)


def _build_fictional_test_lexicon(tmp_path: Path) -> Path:
    """Create a valid v3 lexicon copy in tmp_path extended with 100% fictional brands and series."""
    import hashlib
    import shutil

    src_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    dst_dir = tmp_path / "fictional_lexicon_v3"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("open_value_rules.json", "normalization_and_rules.json", "conventions_v3.md", "truth_schema_v3.json"):
        shutil.copy2(src_dir / fname, dst_dir / fname)

    concepts_doc = json.loads((src_dir / "concepts.json").read_text(encoding="utf-8"))
    manifest_doc = json.loads((src_dir / "manifest.json").read_text(encoding="utf-8"))
    all_cats = ["腕表", "箱包", "首饰/饰品", "服装", "鞋靴", "配饰"]

    def _nk(s: str) -> str:
        return s.replace("®", "").strip().casefold()

    def _make_brand(cid: str, canonical: str, syns: list[str]) -> dict[str, Any]:
        entries = [{"surface": canonical, "normalized_key": _nk(canonical), "is_canonical": True}]
        for s in syns:
            entries.append({"surface": s, "normalized_key": _nk(s), "is_canonical": False})
        return {
            "concept_id": cid,
            "canonical_name": canonical,
            "synonyms": list(syns),
            "synonym_entries": entries,
            "coarse_category": canonical,
            "applicable_attrs": ["brand"],
            "applicable_categories": all_cats,
            "attr_category_scope": {"brand": all_cats},
            "parent_concept_id": None,
            "brand_scope": None,
            "requires_brand_scope": False,
            "export_global_key": True,
            "rule_refs": ["R9.4"],
        }

    def _make_series(
        cid: str,
        canonical: str,
        brand_cid: str,
        syns: list[str] | None = None,
        cats: list[str] | None = None,
    ) -> dict[str, Any]:
        eff_cats = list(cats or all_cats)
        eff_syns = list(syns or [])
        entries = [{"surface": canonical, "normalized_key": _nk(canonical), "is_canonical": True}]
        for s in eff_syns:
            entries.append({"surface": s, "normalized_key": _nk(s), "is_canonical": False})
        return {
            "concept_id": cid,
            "canonical_name": canonical,
            "synonyms": eff_syns,
            "synonym_entries": entries,
            "coarse_category": canonical,
            "applicable_attrs": ["series"],
            "applicable_categories": eff_cats,
            "attr_category_scope": {"series": eff_cats},
            "parent_concept_id": None,
            "brand_scope": [brand_cid],
            "requires_brand_scope": False,
            "export_global_key": True,
            "rule_refs": ["R6.1", "R6.2", "R6.3", "R6.4", "R9.2"],
        }

    extra_brands = [
        _make_brand("brand_aurelia", "Aurelia/奥瑞拉", ["Aurelia", "AURELIA", "奥瑞拉"]),
        _make_brand("brand_solstice", "Solstice/索尔", ["Solstice", "SOLSTICE", "索尔"]),
        _make_brand("brand_vesper", "Vesper/维斯珀", ["Vesper", "VESPER", "维斯珀"]),
        _make_brand("brand_caelum", "Caelum/凯伦", ["Caelum", "CAELUM", "凯伦"]),
        _make_brand("brand_nordic", "Nordic/诺迪", ["Nordic", "NORDIC", "诺迪"]),
    ]
    extra_series = [
        # Jewelry gloss-strip & split sub-series fictional entities
        _make_series("series_aurelia_lumina", "LUMINA", "brand_aurelia", ["Lumina", "星光", "星光系列", "Lumina星光"], ["首饰/饰品"]),
        _make_series("series_aurelia_petalia", "Petalia", "brand_aurelia", [], ["首饰/饰品"]),
        _make_series("series_aurelia_perla", "Perléa", "brand_aurelia", ["Perlea"], ["首饰/饰品"]),
        _make_series("series_aurelia_perla_signature", "Perléa signature", "brand_aurelia", ["Perlea signature"], ["首饰/饰品"]),
        _make_series("series_solstice_florella", "Florella", "brand_solstice", ["星花"], ["首饰/饰品"]),
        _make_series("series_solstice_bright_future", "BRIGHT FUTURE", "brand_solstice", ["Bright Future"], ["首饰/饰品"]),
        _make_series("series_solstice_draco", "DRACO", "brand_solstice", ["Draco"], ["首饰/饰品"]),
        _make_series("series_solstice_draco_spire", "DRACO SPIRE", "brand_solstice", ["Draco Spire"], ["首饰/饰品"]),
        _make_series("series_vesper_1900", "1900®", "brand_vesper", ["1900", "1900系列"], ["首饰/饰品"]),
        _make_series("series_vesper_1900_forge", "1900 FORGE", "brand_vesper", ["1900 Forge"], ["首饰/饰品"]),
        _make_series("series_caelum_celestia", "Célestia", "brand_caelum", ["Celestia"], ["首饰/饰品"]),
        _make_series("series_caelum_celestia_crest", "Célestia Crest", "brand_caelum", ["Celestia Crest"], ["首饰/饰品"]),
        _make_series("series_caelum_aura", "AURA", "brand_caelum", ["Aura"], ["首饰/饰品"]),
        _make_series("series_caelum_prism", "Prism Arc", "brand_caelum", [], ["首饰/饰品"]),
        # Watch fictional entities (including series names containing color words or bilingual CJK tails)
        _make_series("series_nordic_nova_spirit", "NOVA PULSE灵魂", "brand_nordic", [], ["腕表"]),
        _make_series("series_nordic_khaki_field", "卡其荒野", "brand_nordic", [], ["腕表"]),
        _make_series("series_aurelia_blue_orb", "蓝星环", "brand_aurelia", [], ["腕表"]),
        _make_series("series_vesper_chronicle", "纪年型", "brand_vesper", [], ["腕表"]),
        _make_series("series_solstice_mariner", "远航", "brand_solstice", [], ["腕表"]),
        _make_series("series_caelum_horizon", "天际", "brand_caelum", [], ["腕表"]),
    ]

    concepts_doc["concepts"].extend(extra_brands)
    concepts_doc["concepts"].extend(extra_series)
    concepts_doc["counts_by_attr"]["brand"] += len(extra_brands)
    concepts_doc["counts_by_attr"]["series"] += len(extra_series)
    concepts_doc["total_concepts"] = len(concepts_doc["concepts"])

    concepts_path = dst_dir / "concepts.json"
    concepts_path.write_text(json.dumps(concepts_doc, ensure_ascii=False), encoding="utf-8")

    manifest_doc["counts_by_attr"]["brand"] = concepts_doc["counts_by_attr"]["brand"]
    manifest_doc["counts_by_attr"]["series"] = concepts_doc["counts_by_attr"]["series"]
    manifest_doc["total_concepts"] = concepts_doc["total_concepts"]
    for fname, meta in manifest_doc["files"].items():
        meta["sha256"] = hashlib.sha256((dst_dir / fname).read_bytes()).hexdigest()
    (dst_dir / "manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return dst_dir


def test_v4_m1_rework_cause1_model_code_variants() -> None:
    """Cause 1: model_code glued after color/CJK, end-of-title, space-segmented, trailing isolated F, rejections."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Glued after color word in title (9B misses -> fallbackScan recovers)
    r1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_glued_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 格纹 棕色K90123 单肩包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r1["attributes"]["model_code"]["value"] == "K90123"

    # 2. Space-segmented model code at end of title
    r2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_space_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Solstice/索尔", "title": "索尔 黑色 小牛皮 手提包 884210 QXZAB"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r2["attributes"]["model_code"]["value"] == "884210 QXZAB"

    # 3. Glued after color word + trailing isolated ' F' stripped (only isolated F!)
    r3 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_f", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "Vesper/维斯珀", "title": "维斯珀 运动鞋 白色PX7741-309 F"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r3["attributes"]["model_code"]["value"] == "PX7741-309"

    # 4. Attached 'F' without space is preserved (not stripped)
    r4 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_attached_f", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "Vesper/维斯珀", "title": "维斯珀 运动鞋 白色PX7741-309F"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r4["attributes"]["model_code"]["value"] == "PX7741-309F"

    # 5. Two-segment code at end of shoe title (left+right extension)
    r5 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_2seg", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "Nordic/诺迪", "title": "诺迪 小牛皮 板鞋 654321 AAA01"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r5["attributes"]["model_code"]["value"] == "654321 AAA01"

    # 6. Rejections: dimensions, all-zero, shoe size EU42, pure CJK
    r6 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_rej_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Caelum/凯伦", "title": "凯伦 黑色 小牛皮 单肩包 25x14x9cm 00000"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r6["attributes"]["model_code"]["status"] == "missing"

    r7 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_rej_size", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "Vesper/维斯珀", "title": "维斯珀 黑色 运动鞋 EU42"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r7["attributes"]["model_code"]["status"] == "missing"


def test_v4_m1_rework_cause2_hard_negative_routing() -> None:
    """Cause 2 (R1.2): watch-source oversized/clock -> 非主品类; hooked small leather goods -> 箱包; real charm -> 配饰."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Watch source with oversized structured diameter (explicit mm unit, >75mm) -> 非主品类
    r_diam = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_diam", "sourceDataset": "xbiao_watch_products", "item": {"brand_name": "Solstice", "series_name": "圆顶系列", "case_diameter_raw": "135mm", "movement_type": "机械", "title": "Solstice 圆顶系列 机械 135mm"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_diam["category"] == "非主品类"
    assert r_diam["trace"]["route"]["method"] == "cpu"

    # 2. Watch source with generic clock / pendule series name -> 非主品类
    for rid, sname in [("hn_clock", "Table Clock"), ("hn_pendule", "Pendule Classique")]:
        rc = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "xbiao_watch_products", "item": {"brand_name": "Nordic", "series_name": sname, "movement_type": "机械", "title": f"Nordic {sname} 经典"}, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert rc["category"] == "非主品类"
        assert rc["trace"]["route"]["method"] == "cpu"

    # 3. Small leather goods with hooks + bag dimensions -> 箱包 (not 配饰)
    r_phone = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_phone", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Aurelia", "title": "奥瑞拉 黑色 尼龙 带挂钩 手机袋", "size_length": "11", "size_width": "2.5", "size_height": "18"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_phone["category"] == "箱包"

    r_card = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_card", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Vesper", "title": "维斯珀 棕色 涂层帆布 配挂钩 卡片小袋", "size_length": "13", "size_width": "1", "size_height": "9"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_card["category"] == "箱包"

    # 4. Actual bag charm -> 配饰
    r_charm = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_charm", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Caelum", "title": "凯伦 小羊皮 星芒 包挂件 棕色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_charm["category"] == "配饰"


def test_v4_m1_rework_cause3_jewelry_metal_material_and_series(tmp_path: Path) -> None:
    """Cause 3 + 首饰.series: purity word orders, R4.2 first-listed composite, color-concat isolation, series FP guard."""
    lex_dir = _build_fictional_test_lexicon(tmp_path)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Inverted tint + purity (<tint><750>) -> 18K黄金 + 贵金属 (even with coarse structured 材质=750)
    r_750y = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_750y", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Caelum", "series_name": "AURA", "title": "凯伦 AURA 黄K金750 手镯", "properties_map": {"材质": "750"}}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_750y["attributes"]["metal"]["value"] == "18K黄金"
    assert r_750y["attributes"]["material"]["value"] == "贵金属"

    # 2. Inverted white/rose purity forms preserve exact purity + tint (never collapse to hypernym)
    r_w18 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_w18", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Solstice", "title": "索尔 白K金18K 钻石 戒指"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_w18["attributes"]["metal"]["value"] == "18K白金"
    assert r_w18["attributes"]["material"]["value"] == "贵金属"

    r_r750 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_r750", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Vesper", "title": "维斯珀 粉红金750 钻石 吊坠", "properties_map": {"材质": "750"}}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_r750["attributes"]["metal"]["value"] == "18K玫瑰金"
    assert r_r750["attributes"]["material"]["value"] == "贵金属"

    # 3. Non-precious composite R4.2 first-listed: whitespace-juxtaposed & delimited list
    r_ceramic = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_ceramic", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 陶瓷 镀金 手镯"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_ceramic["attributes"]["material"]["value"] == "陶瓷"
    assert r_ceramic["attributes"]["metal"]["status"] == "missing"

    r_copper = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_copper", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 铜/镀金/树脂,皮 项链"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_copper["attributes"]["material"]["value"] == "铜"
    assert r_copper["attributes"]["metal"]["status"] == "missing"

    # 4. Color concatenation (<metallic_color><color>) -> color=拼色, NO metal, NO material
    r_cc = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_cc", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金蓝色 耳环", "properties_map": {"主颜色": "玫瑰金蓝色"}, "properties_text": "主颜色: 玫瑰金蓝色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_cc["attributes"]["color"]["value"] == "拼色"
    assert r_cc["attributes"]["metal"]["status"] == "missing"
    assert r_cc["attributes"]["material"]["status"] == "missing"

    # 5. 首饰.series false positive guard (no spurious series from 玫瑰金 / 19号)
    r_sfp1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_sfp1", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Caelum/凯伦", "title": "凯伦 18K玫瑰金 钻石 项链"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_sfp1["attributes"]["series"]["status"] == "missing"

    r_sfp2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_sfp2", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "title": "维斯珀 金属 19号 戒指"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_sfp2["attributes"]["series"]["status"] == "missing"


def test_v4_m1_rework_cause4_and_cause5_multicolor_and_materials() -> None:
    """Cause 4 (R5.1 multicolor + apparel ruling) & Cause 5 (EVA sole override, finer calfskin, 绒面->麂皮)."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # Cause 4: structured and text multi-color -> 拼色
    for rid, cat, key, col_val, title in [
        ("mc_c1", "箱包", "主颜色", "蓝色/绿色", "奥瑞拉 单肩包"),
        ("mc_c2", "箱包", "颜色", "白及银", "索尔 手提包"),
        ("mc_c3", "箱包", "颜色", "粉色,灰色", "维斯珀 斜挎包"),
        ("mc_c4", "鞋靴", "主颜色", "黄色/紫色/蓝色", "诺迪 运动鞋"),
    ]:
        r = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "std_sku_products", "item": {"category_name": cat, "brand_name": "Aurelia", "title": title, "properties_map": {key: col_val}}, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert r["attributes"]["color"]["value"] == "拼色", f"{rid} expected 拼色, got {r['attributes']['color']}"

    # Apparel ruling preserved: description mentions 拼色, trailing color slot says 蓝色 -> 蓝色
    r_app = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_apparel", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "服装", "brand_name": "Nordic", "title": "诺迪 条纹拼色针织开衫 女 蓝色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app["attributes"]["color"]["value"] == "蓝色"

    # Cause 5a: EVA sole in structured field overridden by title upper material 小牛皮
    r_eva = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_eva", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "Aurelia", "material_name": "EVA", "title": "奥瑞拉 白色 小牛皮 运动鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_eva["attributes"]["material"]["value"] == "小牛皮"

    # Cause 5b: Same-entity finer subtype refinement via public lexicon hierarchy
    r_fine_shoe = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_fine_shoe", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "Solstice", "material_name": "小牛皮", "title": "索尔 黑色 粒面小牛皮 乐福鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_fine_shoe["attributes"]["material"]["value"] == "粒面小牛皮"

    r_fine_bag = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_fine_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Vesper", "material_name": "小牛皮", "title": "维斯珀 黑色 光滑小牛皮 单肩包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_fine_bag["attributes"]["material"]["value"] == "光滑小牛皮"

    # Cause 5c: 绒面 -> 麂皮
    r_suede = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_suede", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "Caelum", "material_name": "绒面", "title": "凯伦 棕色 绒面 豆豆鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_suede["attributes"]["material"]["value"] == "麂皮"


def test_v4_m1_rework_cause6_7_8_and_dial_color(tmp_path: Path) -> None:
    """Cause 6 (functions R8.3), Cause 7 (movement_model R4.5), Cause 8 (luggage dimensions_cm), watch dial_color."""
    lex_dir = _build_fictional_test_lexicon(tmp_path)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))

    def _hallucinating_series_fn_9b(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = body.get("response_format") or {}
        props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        out: dict[str, Any] = {
            k: ({"source_field": "", "span": "", "values": []} if "values" in (v.get("properties") or {}) else {"source_field": "", "span": "", "value": None})
            for k, v in props.items()
        }
        user_msg = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "纪年型" in user_msg and "functions" in out:
            # Simulate 9B hallucinating 日期显示 from a non-synonym fictional series name 纪年型
            out["functions"] = {"source_field": "title", "span": "纪年型", "values": ["日期显示"]}
        return httpx.Response(
            200,
            json={
                "id": "cmpl_c678",
                "object": "chat.completion",
                "model": "mock-9b",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(out, ensure_ascii=False)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_hallucinating_series_fn_9b))

    # Cause 6 + dial_color fallback: non-synonym series + 上市年份/发售日期 -> functions MUST be missing; 蓝盘 -> dial_color=蓝色
    r_ser = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "fn_ser",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "腕表",
                    "brand_name": "Vesper/维斯珀",
                    "series_name": "纪年型",
                    "title": "维斯珀 纪年型 精钢表壳 蓝盘 36mm 自动机械腕表",
                    "properties_map": {"上市年份": "2020", "发售日期": "2020-05"},
                    "properties_text": "上市年份: 2020; 发售日期: 2020-05",
                },
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_ser["attributes"]["functions"]["status"] == "missing"
    assert r_ser["attributes"]["dial_color"]["value"] == "蓝色"

    # Cause 6 explicit lexicon synonyms ARE extracted
    r_fn_ok = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "fn_ok",
                "sourceDataset": "xbiao_watch_products",
                "item": {
                    "brand_name": "索尔",
                    "series_name": "远航",
                    "title": "索尔 远航 计时码表 月相 42mm 腕表",
                    "functions": "日期显示",
                    "raw_specs": {"表底": "背透"},
                },
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert set(r_fn_ok["attributes"]["functions"]["value"]) == {"日期显示", "计时", "月相", "透底"}

    # Cause 7: movement_model short 3-letter alpha code & ligne ''' notation (fictional codes)
    for rid, mm_raw, exp_mm in [
        ("mm_alpha", "MKX", "MKX"),
        ("mm_l1", "12''' 100", "12 100"),
        ("mm_l2", "10½'''", "10 1/2"),
    ]:
        rm = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={
                    "recordId": rid,
                    "sourceDataset": "xbiao_watch_products",
                    "item": {
                        "brand_name": "诺迪",
                        "movement_type": "自动机械",
                        "movement_model": mm_raw,
                        "case_diameter_raw": "40mm",
                        "title": "诺迪 精钢表壳 银色表盘 40mm 腕表",
                    },
                    "images": [],
                },
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert rm["attributes"]["movement_model"]["value"] == exp_mm
        assert rm["attributes"]["dial_color"]["value"] == "银色"

    # Cause 8: luggage single-axis dimensions_cm (20寸 / 26英寸) from structured size_name & title
    r_lug1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "lug_20", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Nordic", "size_name": "20寸", "title": "诺迪 银色 铝镁合金 20寸 拉杆箱"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_lug1["attributes"]["dimensions_cm"]["value"] == "20寸"

    r_lug2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "lug_26", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "箱包", "brand_name": "Nordic", "title": "诺迪 黑色 聚碳酸酯 26英寸 旅行箱"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_lug2["attributes"]["dimensions_cm"]["value"] == "26英寸"


def test_v4_m1_rework_cause9_a11_fault_injection_mock_replay_and_cli(tmp_path: Path) -> None:
    """Cause 9 (A11): deterministic offline fault injection across all 6 fault types in mock, replay v2, and CLI."""
    from io import BytesIO
    from PIL import Image

    from product_intel.offline_eval import main as offline_eval_main
    from product_intel.offline_eval import run_offline_eval_v4
    from product_intel.v4_fault_injection import A11_FAULT_TYPES
    from tools.attr_eval.cli import main as attr_eval_main
    from tools.attr_eval.lexicon import load_lexicon
    from tools.attr_eval.schema import load_fault_manifest, load_predictions_jsonl
    from tools.attr_eval.score import evaluate_suite

    # Build a valid 128x128 synthetic PNG for recording a clean v2 replay bundle
    png_buf = BytesIO()
    Image.new("RGB", (128, 128), color=(90, 140, 210)).save(png_buf, format="PNG")
    ok_png = png_buf.getvalue()

    records: list[dict[str, Any]] = [
        # 2 ambiguous records with images -> trigger visual 4B routing (eligible for image_fetch_failed + LLM route faults)
        {
            "id": "a11_vis_1",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "奢侈品", "brand_name": "Aurelia", "title": "Aurelia 经典新款 AX-01"},
            "images": ["http://img.offline.local/vis1.png"],
        },
        {
            "id": "a11_vis_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "奢侈品", "brand_name": "Solstice", "title": "Solstice 经典黑色 SX-02"},
            "images": ["http://img.offline.local/vis2.png"],
        },
        # 6 CPU-routed records with unconsumed text -> trigger 9B extraction
        {
            "id": "a11_bag_1",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "箱包", "brand_name": "Aurelia", "title": "奥瑞拉 黑色 小羊皮 单肩包"},
            "images": [],
        },
        {
            "id": "a11_bag_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "箱包", "brand_name": "Solstice", "title": "索尔 白色 小牛皮 手提包"},
            "images": [],
        },
        {
            "id": "a11_shoe_1",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "鞋靴", "brand_name": "Vesper", "title": "维斯珀 白色 运动鞋"},
            "images": [],
        },
        {
            "id": "a11_shoe_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "鞋靴", "brand_name": "Nordic", "title": "诺迪 黑色 小牛皮 乐福鞋"},
            "images": [],
        },
        {
            "id": "a11_jwl_1",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "brand_name": "Caelum", "title": "凯伦 18K玫瑰金 手镯"},
            "images": [],
        },
        {
            "id": "a11_watch_1",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "腕表", "brand_name": "Vesper", "title": "维斯珀 精钢 蓝盘 40mm 腕表"},
            "images": [],
        },
    ]

    lex_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    lex = load_lexicon(lex_dir)

    # 1. Mock mode A11 fault injection (zero external network, all 6 fault types)
    mock_manifest_path = tmp_path / "a11_mock_manifest.json"
    mock_preds_path = tmp_path / "a11_mock_preds.jsonl"
    mock_report = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="mock",
            concurrency=2,
            fault_inject_preset="a11",
            fault_count_per_type=1,
            fault_seed=42,
            export_fault_manifest_path=mock_manifest_path,
            export_predictions_path=mock_preds_path,
        )
    )
    assert mock_report["faultInjection"]["allFired"] is True
    assert mock_report["faultInjection"]["plannedCount"] == len(A11_FAULT_TYPES)
    assert mock_report["faultInjection"]["firedCount"] == len(A11_FAULT_TYPES)
    assert mock_report["summary"]["failedRecords"] == len(A11_FAULT_TYPES)
    assert mock_report["summary"]["succeededRecords"] == len(records) - len(A11_FAULT_TYPES)

    mock_faults = load_fault_manifest(mock_manifest_path)
    mock_preds = load_predictions_jsonl(mock_preds_path, lexicon=lex)
    assert {f.fault_type for f in mock_faults} == set(A11_FAULT_TYPES)
    mock_eval = evaluate_suite(lexicon=lex, fault_injections=mock_faults, fault_predictions=mock_preds)
    assert mock_eval["metrics"]["A11"]["status"] == "pass"
    assert mock_eval["metrics"]["A11"]["rate"] == 1.0
    assert mock_eval["metrics"]["A11"]["marked_failed"] == len(A11_FAULT_TYPES)

    # 2. Record a clean v2 replay bundle (using offline mock transports), then inject all 6 faults in strict replay mode!
    bundle_path = tmp_path / "clean_v2_bundle.db"
    img_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=ok_png, headers={"content-type": "image/png"}, request=req)
    )
    rec_report = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="record",
            record_db_path=bundle_path,
            replay_format="v2",
            concurrency=2,
            include_images=True,
            transport=_make_empty_9b_transport(),
            image_transport=img_transport,
        )
    )
    assert rec_report["summary"]["succeededRecords"] == len(records)
    assert rec_report["summary"]["failedRecords"] == 0

    replay_manifest_path = tmp_path / "a11_replay_manifest.json"
    replay_preds_path = tmp_path / "a11_replay_preds.jsonl"
    replay_report = asyncio.run(
        run_offline_eval_v4(
            records=None,  # loaded from frozen v2 bundle snapshots!
            mode="replay",
            replay_db_path=bundle_path,
            replay_format="v2",
            concurrency=2,
            include_images=True,
            fault_inject_preset="a11",
            fault_count_per_type=1,
            fault_seed=7,
            export_fault_manifest_path=replay_manifest_path,
            export_predictions_path=replay_preds_path,
        )
    )
    assert replay_report["faultInjection"]["allFired"] is True
    assert replay_report["faultInjection"]["firedCount"] == len(A11_FAULT_TYPES)
    assert replay_report["summary"]["failedRecords"] == len(A11_FAULT_TYPES)
    assert replay_report["summary"]["succeededRecords"] == len(records) - len(A11_FAULT_TYPES)
    # Non-injected records MUST keep 100% replay parity!
    assert replay_report["replayParity"]["mismatchedRecords"] == 0
    assert replay_report["replayParity"]["skippedInjectedRecords"] == len(A11_FAULT_TYPES)

    # Verify end-to-end through official tools/attr_eval CLI `score --fault-manifest ... --fault-predictions ...`!
    score_json_path = tmp_path / "a11_cli_score.json"
    rc_score = attr_eval_main(
        [
            "score",
            "--lexicon",
            str(lex_dir),
            "--fault-manifest",
            str(replay_manifest_path),
            "--fault-predictions",
            str(replay_preds_path),
            "--out-json",
            str(score_json_path),
        ]
    )
    assert rc_score == 0
    score_data = json.loads(score_json_path.read_text(encoding="utf-8"))
    assert score_data["metrics"]["A11"]["status"] == "pass"
    assert score_data["metrics"]["A11"]["rate"] == 1.0
    assert sorted(score_data["metrics"]["A11"]["by_fault_type"].keys()) == sorted(A11_FAULT_TYPES)

    # 3. Verify CLI end-to-end (`offline_eval.main`) in replay mode with --fault-inject-preset a11
    cli_manifest = tmp_path / "cli_a11_manifest.json"
    cli_preds = tmp_path / "cli_a11_preds.jsonl"
    cli_out = tmp_path / "cli_a11_report.json"
    rc_cli = offline_eval_main(
        [
            "--engine",
            "v4",
            "--mode",
            "replay",
            "--replay-db",
            str(bundle_path),
            "--default-model",
            "tencent/WeMM-Ecom-9B-FP8",
            "--advanced-model",
            "Qwen/Qwen3-VL-4B-Instruct-FP8",
            "--fault-inject-preset",
            "a11",
            "--fault-seed",
            "42",
            "--export-fault-manifest",
            str(cli_manifest),
            "--export-predictions",
            str(cli_preds),
            "--output",
            str(cli_out),
        ]
    )
    assert rc_cli == 0
    cli_rep = json.loads(cli_out.read_text(encoding="utf-8"))
    assert cli_rep["faultInjection"]["allFired"] is True
    assert cli_rep["summary"]["failedRecords"] == len(A11_FAULT_TYPES)
    cli_eval = evaluate_suite(
        lexicon=lex,
        fault_injections=load_fault_manifest(cli_manifest),
        fault_predictions=load_predictions_jsonl(cli_preds, lexicon=lex),
    )
    assert cli_eval["metrics"]["A11"]["status"] == "pass"
    assert cli_eval["metrics"]["A11"]["rate"] == 1.0


# =============================================================================
# M1 Round-3 Synthetic Regression Tests (Fictional Entities, Full Rule Coverage)
# =============================================================================


def _make_r3_mock_client(
    handler: Any = None,
    *,
    default_route_category: str = "首饰/饰品",
) -> ModelClient:
    """Create a deterministic offline ModelClient supporting both 4B route and 9B text schemas."""

    def _injector(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = body.get("response_format") or {}
        props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        user_txt = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "saleObject" in props and "category" in props:
            cat = (
                "腕表"
                if any(tok in user_txt for tok in ("腕表", "机械表", "表壳", "蓝盘", "表带"))
                else default_route_category
            )
            out: dict[str, Any] = {
                "category": cat,
                "saleObject": cat,
                "evidence": "mock_route",
                "relation": "whole_product",
                "confidence": "high",
                "textImageConflict": False,
            }
        else:
            out = {
                k: (
                    {"source_field": "", "span": "", "values": []}
                    if "values" in ((v.get("properties") or {}) if isinstance(v, dict) else {})
                    else {"source_field": "", "span": "", "value": None}
                )
                for k, v in props.items()
            }
            if handler is not None:
                for k, v in (handler(user_txt, props) or {}).items():
                    if k in props:
                        out[k] = v
        return _json_completion_response(out)

    return ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_injector))


def test_v4_m1r3_gap1_watch_dial_color_standalone_and_part_isolation(tmp_path: Path) -> None:
    """M1R3 Gap 1 (A3 腕表.dial_color): standalone unqualified watch colors count as dial_color; explicit non-dial parts excluded."""
    lex_dir = _build_fictional_test_lexicon(tmp_path)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))
    empty_client = _make_r3_mock_client(default_route_category="腕表")

    positive_cases = [
        ("r3_w_blue", "lxa_market_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 腕表 蓝色 WT-1001"}, "蓝色"),
        ("r3_w_black", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 机械表 黑色 WT-1002"}, "黑色"),
        ("r3_w_silver", "lxa_market_products", {"category_name": "腕表", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 蓝星环 腕表 银白色 WT-1003"}, "银色"),
        ("r3_w_champagne", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 香槟金 WT-1004"}, "金色"),
        ("r3_w_rosegold", "lxa_market_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 腕表 玫瑰金色 WT-1005"}, "玫瑰金色"),
        ("r3_w_mop", "lxa_market_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 腕表 白贝母 WT-1006"}, "白色"),
        ("r3_w_midnight", "lxa_market_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 腕表 午夜蓝 WT-1007"}, "蓝色"),
        ("r3_w_olive", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 橄榄绿 WT-1008"}, "绿色"),
        ("r3_w_single", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 黑 WT-1009"}, "黑色"),
        ("r3_w_multi", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 黑白 WT-1010"}, "拼色"),
        ("r3_w_slash_multi", "lxa_market_products", {"category_name": "腕表", "brand_name": "Nordic/诺迪", "title": "诺迪 卡其荒野 腕表 蓝/白 WT-1011"}, "拼色"),
        ("r3_w_face", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 黑面 WT-1012"}, "黑色"),
        ("r3_w_skeleton", "lxa_market_products", {"category_name": "腕表", "brand_name": "Nordic/诺迪", "title": "诺迪 NOVA PULSE灵魂 腕表 镂空 WT-1013"}, "镂空"),
        ("r3_w_subname", "ahs_unmapped_sku_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 WT-1014 腕表", "sub_name": "腕表 蓝色"}, "蓝色"),
        ("r3_w_prop_main", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 WT-1015 腕表", "properties_map": {"主颜色": "白色"}}, "白色"),
        ("r3_w_blue_steel", "lxa_market_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 蓝色 精钢表壳 腕表"}, "蓝色"),
        ("r3_w_explicit_beats_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 蓝盘 黑色鳄鱼皮表带 腕表", "properties_map": {"主颜色": "黑色"}}, "蓝色"),
        ("r3_w_standalone_beats_strap", "lxa_market_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 黑色鳄鱼皮表带 腕表 白色 WT-1016"}, "白色"),
    ]
    for rid, ds, item, exp in positive_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": ds, "item": item, "images": []},
                model_client=empty_client,
                allow_visual_routing=False,
            )
        )
        assert res["category"] == "腕表", f"{rid}: wrong category {res['category']}"
        assert res["attributes"]["dial_color"]["value"] == exp, f"{rid}: got {res['attributes']['dial_color']}, exp {exp}"

    negative_cases = [
        ("r3_w_neg_bezel", "std_sku_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 精钢表壳 绿色陶瓷表圈 41mm 腕表"}),
        ("r3_w_neg_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 精钢表壳 黑色鳄鱼皮表带 40mm 腕表"}),
        ("r3_w_neg_space_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 精钢表壳 黑色 表带 40mm 腕表"}),
        ("r3_w_neg_case", "std_sku_products", {"category_name": "腕表", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 蓝星环 18K玫瑰金表壳 鳄鱼皮表带 腕表"}),
        ("r3_w_neg_18k_bare", "std_sku_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 18K玫瑰金 自动机械 39mm 腕表"}),
        ("r3_w_neg_bezel_bicolor", "std_sku_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 红蓝圈 精钢 40mm 腕表"}),
        ("r3_w_neg_twotone", "std_sku_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 间金 精钢18K黄金 36mm 自动机械腕表"}),
        ("r3_w_neg_hands", "std_sku_products", {"category_name": "腕表", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 蓝星环 蓝钢指针 精钢 33mm 腕表"}),
        ("r3_w_neg_meter", "std_sku_products", {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 精钢 防水 300 米 自动机械腕表"}),
        ("r3_w_neg_khaki_series", "std_sku_products", {"category_name": "腕表", "brand_name": "Nordic/诺迪", "series_name": "卡其荒野", "title": "诺迪 卡其荒野 自动机械 38mm 腕表"}),
        ("r3_w_neg_blue_series", "lxa_market_products", {"category_name": "腕表", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 蓝星环 精钢 33mm 腕表"}),
        ("r3_w_neg_bare_mop", "lxa_market_products", {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 腕表 珍珠母贝 WT-1017"}),
        ("r3_w_neg_prop_strap_color", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 精钢表壳 40mm 腕表", "properties_text": "表带颜色: 黑色; 表壳材质: 精钢"}),
        ("r3_w_neg_prop_strap_mat", "std_sku_products", {"category_name": "腕表", "brand_name": "Caelum/凯伦", "title": "凯伦 天际 40mm 腕表", "properties_text": "表壳材质: 精钢; 表带材质: 黑色牛皮"}),
    ]
    for rid, ds, item in negative_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": ds, "item": item, "images": []},
                model_client=empty_client,
                allow_visual_routing=False,
            )
        )
        assert res["category"] == "腕表", f"{rid}: wrong category {res['category']}"
        assert res["attributes"]["dial_color"]["status"] == "missing", f"{rid}: expected missing, got {res['attributes']['dial_color']}"

    # Adversarial 9B picks strap/bezel colors -> blocked; recovers explicit dial color when present; valid shade accepted
    adv_client = _make_r3_mock_client(
        lambda txt, _props: (
            {"dial_color": {"source_field": "title", "span": "黑色", "value": "黑色"}}
            if "黑色鳄鱼皮表带" in txt
            else (
                {"dial_color": {"source_field": "title", "span": "绿色", "value": "绿色"}}
                if "绿色陶瓷表圈" in txt
                else (
                    {"dial_color": {"source_field": "properties_text", "span": "黑色", "value": "黑色"}}
                    if "表带颜色: 黑色" in txt
                    else (
                        {"dial_color": {"source_field": "title", "span": "珍珠白", "value": "白色"}}
                        if "珍珠白" in txt
                        else {}
                    )
                )
            )
        ),
        default_route_category="腕表",
    )
    for rid, item, exp in [
        ("r3_w_adv_recover", {"category_name": "腕表", "brand_name": "Caelum", "title": "凯伦 天际 蓝盘 黑色鳄鱼皮表带 腕表"}, "蓝色"),
        ("r3_w_adv_strap_block", {"category_name": "腕表", "brand_name": "Caelum", "title": "凯伦 天际 精钢表壳 黑色鳄鱼皮表带 腕表"}, None),
        ("r3_w_adv_bezel_block", {"category_name": "腕表", "brand_name": "Vesper", "title": "维斯珀 纪年型 精钢 绿色陶瓷表圈 腕表"}, None),
        ("r3_w_adv_prop_block", {"category_name": "腕表", "brand_name": "Caelum", "title": "凯伦 天际 精钢 40mm 腕表", "properties_text": "表带颜色: 黑色"}, None),
        ("r3_w_adv_pearl_ok", {"category_name": "腕表", "brand_name": "Nordic", "title": "诺迪 机械表 珍珠白 WT-1018"}, "白色"),
    ]:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "std_sku_products", "item": item, "images": []},
                model_client=adv_client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["dial_color"]["value"] == exp, f"{rid}: got {res['attributes']['dial_color']}, exp {exp}"


def test_v4_m1r3_gap2_jewelry_material_color_isolation_and_delimited_list(tmp_path: Path) -> None:
    """M1R3 Gap 2 (A2 首饰.material): color-concat never leaks metal/material even under adversarial 9B; explicit delimited list wins R4.2 first item."""
    lex_dir = _build_fictional_test_lexicon(tmp_path)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))
    empty_client = _make_r3_mock_client()

    # 1. Adversarial 9B tries to extract metal=玫瑰金 & material=贵金属 from color strings, or 小牛皮 instead of delimited list first item
    def _adv_jwl_9b(txt: str, _props: dict[str, Any]) -> dict[str, Any]:
        if "玫瑰金蓝色" in txt and "铜/镀金/树脂,皮" in txt:
            return {
                "color": {"source_field": "title", "span": "玫瑰金蓝色", "value": "拼色"},
                "metal": {"source_field": "title", "span": "玫瑰金", "value": "玫瑰金"},
                "material": {"source_field": "title", "span": "小牛皮", "value": "小牛皮"},
            }
        if any(k in txt for k in ("玫瑰金蓝色", "玫瑰金深蓝色", "玫瑰金深蓝", "玫瑰金天蓝", "蓝色玫瑰金", "玫瑰金/蓝", "玫瑰金/藏青", "玫瑰金蓝")):
            sf = "properties_text" if "主颜色: 玫瑰金蓝色" in txt and "经典 耳环" in txt else "title"
            return {
                "metal": {"source_field": sf, "span": "玫瑰金", "value": "玫瑰金"},
                "material": {"source_field": sf, "span": "玫瑰金", "value": "贵金属"},
            }
        if "小牛皮" in txt and any(k in txt for k in ("铜/镀金/树脂,皮", "树脂/水钻", "黄铜/水晶", "陶瓷/珍珠")):
            return {"material": {"source_field": "title", "span": "小牛皮", "value": "小牛皮"}}
        return {}

    adv_client = _make_r3_mock_client(_adv_jwl_9b)

    # Color concatenation isolation (both empty-9B and adversarial-9B)
    cc_items = [
        ("r3_j_cc1", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金蓝色 耳环"}),
        ("r3_j_cc2", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金深蓝色 手镯"}),
        ("r3_j_cc3", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金深蓝 耳环"}),
        ("r3_j_cc4", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金天蓝 手镯"}),
        ("r3_j_cc5", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 蓝色玫瑰金 项链"}),
        ("r3_j_cc6", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金/蓝 耳环"}),
        ("r3_j_cc7", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金/藏青 耳环"}),
        ("r3_j_cc8", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 玫瑰金蓝 手镯"}),
        ("r3_j_cc_prop", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 经典 耳环", "properties_text": "主颜色: 玫瑰金蓝色"}),
    ]
    for cl_name, cl in (("empty", empty_client), ("adv9b", adv_client)):
        for rid, item in cc_items:
            res = asyncio.run(
                run_single_v4(
                    compiled=compiled,
                    record={"recordId": f"{rid}_{cl_name}", "sourceDataset": "std_sku_products", "item": item, "images": []},
                    model_client=cl,
                    allow_visual_routing=False,
                )
            )
            assert res["attributes"]["metal"]["status"] == "missing", f"{rid}_{cl_name}: metal leaked {res['attributes']['metal']}"
            assert res["attributes"]["material"]["status"] == "missing", f"{rid}_{cl_name}: material leaked {res['attributes']['material']}"

    # Positive protection: real precious metal + gemstone & ceramic + color stay intact
    pos_cases = [
        ("r3_j_18k_mop", {"category_name": "首饰", "brand_name": "Solstice", "title": "索尔 18K玫瑰金白贝母 项链"}, "18K玫瑰金", "贵金属"),
        ("r3_j_rg_mop", {"category_name": "首饰", "brand_name": "Solstice", "title": "索尔 玫瑰金白贝母 项链"}, "玫瑰金", "贵金属"),
        ("r3_j_rg_onyx", {"category_name": "首饰", "brand_name": "Solstice", "title": "索尔 玫瑰金黑玛瑙 手链"}, "玫瑰金", "贵金属"),
        ("r3_j_ceramic_blue", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 陶瓷蓝色 手镯"}, None, "陶瓷"),
        ("r3_j_r43_precious", {"category_name": "首饰", "brand_name": "Caelum", "title": "凯伦 18K玫瑰金 编织手链 18K玫瑰金/编织绳"}, "18K玫瑰金", "贵金属"),
    ]
    for rid, item, exp_metal, exp_mat in pos_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "std_sku_products", "item": item, "images": []},
                model_client=empty_client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["metal"]["value"] == exp_metal, f"{rid}: metal {res['attributes']['metal']}"
        assert res["attributes"]["material"]["value"] == exp_mat, f"{rid}: material {res['attributes']['material']}"

    # Explicit delimited material list R4.2 first-item priority over earlier product-name material words
    list_cases = [
        ("r3_j_list_1", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 编织手链 铜/镀金/树脂,皮"}, "铜"),
        ("r3_j_list_cc_combo", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 玫瑰金蓝色 小牛皮 编织手链 铜/镀金/树脂,皮"}, "铜"),
        ("r3_j_list_brass", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Aurelia", "title": "奥瑞拉 皮革 编织手镯 黄铜/玻璃,织物"}, "黄铜"),
        ("r3_j_list_plated", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 珍珠 项链 镀金/树脂/人造珍珠"}, "镀金"),
        ("r3_j_list_rhinestone", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 手链 树脂/水钻"}, "树脂"),
        ("r3_j_list_crystal", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 手链 黄铜/水晶"}, "黄铜"),
        ("r3_j_list_faux_pearl", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 手链 陶瓷/人造珍珠"}, "陶瓷"),
        ("r3_j_list_subname", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 编织手链", "sub_name": "铜/镀金/树脂,皮"}, "铜"),
        ("r3_j_list_struct_prop", "std_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 编织手链", "properties_map": {"材质": "铜/镀金/树脂,皮"}}, "铜"),
        ("r3_j_list_pure_gems_keep", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "Nordic", "title": "诺迪 小牛皮 手链 珍珠/水晶"}, "小牛皮"),
    ]
    for cl_name, cl in (("empty", empty_client), ("adv9b", adv_client)):
        for rid, ds, item, exp_mat in list_cases:
            res = asyncio.run(
                run_single_v4(
                    compiled=compiled,
                    record={"recordId": f"{rid}_{cl_name}", "sourceDataset": ds, "item": item, "images": []},
                    model_client=cl,
                    allow_visual_routing=False,
                )
            )
            assert res["attributes"]["metal"]["status"] == "missing", f"{rid}_{cl_name}: unexpected metal {res['attributes']['metal']}"
            assert res["attributes"]["material"]["value"] == exp_mat, f"{rid}_{cl_name}: got {res['attributes']['material']}, exp {exp_mat}"


def test_v4_m1r3_gap3_jewelry_series_gloss_strip_subseries_and_scorer(tmp_path: Path) -> None:
    """M1R3 Gap 3 (A2 首饰.series): R6.2 CJK gloss strip, split parent+sub-series refinement, non-regression, and official attr_eval scoring."""
    from tools.attr_eval.lexicon import load_lexicon
    from tools.attr_eval.schema import GoldRecord, GoldSlot, validate_prediction_record
    from tools.attr_eval.score import evaluate_suite

    lex_dir = _build_fictional_test_lexicon(tmp_path)
    lex = load_lexicon(lex_dir)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir=lex_dir))
    empty_client = _make_r3_mock_client()

    def _adv_ser_9b(txt: str, _props: dict[str, Any]) -> dict[str, Any]:
        if "case_s1900_t1900forge" in txt:
            return {"series": {"source_field": "title", "span": "1900 Forge", "value": "1900 FORGE"}}
        if "case_s1900_tforge" in txt or "case_only_forge" in txt:
            return {"series": {"source_field": "title", "span": "Forge", "value": "Forge"}}
        if "case_s1900forge_t1900" in txt:
            return {"series": {"source_field": "title", "span": "1900", "value": "1900"}}
        if "Vintage Lumina星光系列" in txt:
            return {"series": {"source_field": "title", "span": "Vintage Lumina星光系列", "value": "Vintage Lumina星光"}}
        if "Lumina星光系列" in txt:
            return {"series": {"source_field": "title", "span": "Lumina星光系列", "value": "Lumina星光"}}
        if "Florella星花系列" in txt:
            return {"series": {"source_field": "title", "span": "Florella星花系列", "value": "Florella星花"}}
        if "case_conflict" in txt:
            return {"series": {"source_field": "title", "span": "Prism Arc", "value": "Prism Arc"}}
        return {}

    adv_client = _make_r3_mock_client(_adv_ser_9b)

    series_cases = [
        # R6.2 trailing CJK description gloss stripped to official fictional lexicon concept
        ("r3_s_lum_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Lumina星光系列 18K黄金 白贝母 项链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_vint_lum", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Vintage Lumina星光系列 18K玫瑰金 红玉髓 手链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_sweet_lum", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Sweet Lumina星光系列 18K黄金 耳钉"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_space_lum", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Lumina 星光系列 18K黄金 项链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_cjk_lum", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 星光系列 18K黄金 项链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_struct_lum_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "series_name": "LUMINA", "title": "奥瑞拉 Lumina星光系列 18K黄金 项链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_struct_lum_vint", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "series_name": "LUMINA", "title": "奥瑞拉 Vintage Lumina星光系列 18K黄金 项链"}, "ok", "LUMINA", "series_aurelia_lumina"),
        ("r3_s_florella", "std_sku_products", {"category_name": "首饰", "brand_name": "Solstice/索尔", "title": "索尔 Florella星花系列 18K白金 钻石 戒指"}, "ok", "Florella", "series_solstice_florella"),
        ("r3_s_bf", "std_sku_products", {"category_name": "首饰", "brand_name": "Solstice/索尔", "title": "索尔 Bright Future公益款系列 925银 黑陶瓷 戒指"}, "ok", "BRIGHT FUTURE", "series_solstice_bright_future"),
        ("r3_s_petalia", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Petalia花瓣系列 18K黄金 耳环"}, "ok", "Petalia", "series_aurelia_petalia"),
        ("r3_s_1900_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "series_name": "1900双环系列", "title": "维斯珀 1900双环系列 925银 戒指"}, "ok", "1900®", "series_vesper_1900"),
        # Split parent + sub-series (同实体细分取细)
        ("r3_s_1900_forge_text", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "title": "维斯珀 1900系列 925银 Forge 系列 项链 case_only_forge"}, "ok", "1900 FORGE", "series_vesper_1900_forge"),
        ("r3_s_1900_forge_s1900_t1900f", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "series_name": "1900", "title": "维斯珀 1900 Forge 925银 项链 case_s1900_t1900forge"}, "ok", "1900 FORGE", "series_vesper_1900_forge"),
        ("r3_s_1900_forge_s1900_tf", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "series_name": "1900", "title": "维斯珀 1900系列 925银 Forge 系列 项链 case_s1900_tforge"}, "ok", "1900 FORGE", "series_vesper_1900_forge"),
        ("r3_s_1900_forge_s1900f_t1900", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "series_name": "1900 FORGE", "title": "维斯珀 1900系列 925银 项链 case_s1900forge_t1900"}, "ok", "1900 FORGE", "series_vesper_1900_forge"),
        ("r3_s_draco_spire", "std_sku_products", {"category_name": "首饰", "brand_name": "Solstice/索尔", "title": "索尔 Draco系列 18K玫瑰金 Spire 系列 手镯"}, "ok", "DRACO SPIRE", "series_solstice_draco_spire"),
        ("r3_s_celestia_crest", "std_sku_products", {"category_name": "首饰", "brand_name": "Caelum/凯伦", "title": "凯伦 Célestia系列 18K白金 Crest 系列 戒指"}, "ok", "Célestia Crest", "series_caelum_celestia_crest"),
        ("r3_s_perla_sig", "std_sku_products", {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Perléa系列 18K玫瑰金 Signature 系列 手镯"}, "ok", "Perléa signature", "series_aurelia_perla_signature"),
        # Non-regression: parent alone, watch bilingual canonical preserved, true series conflict
        ("r3_s_1900_only", "std_sku_products", {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "title": "维斯珀 1900系列 925银 窄版戒指"}, "ok", "1900®", "series_vesper_1900"),
        ("r3_s_watch_nova_spirit", "xbiao_watch_products", {"brand_name": "Nordic/诺迪", "series_name": "NOVA PULSE灵魂", "title": "诺迪 NOVA PULSE灵魂系列 钛金属 腕表"}, "ok", "NOVA PULSE灵魂", "series_nordic_nova_spirit"),
        ("r3_s_conflict", "std_sku_products", {"category_name": "首饰", "brand_name": "Caelum/凯伦", "series_name": "AURA", "title": "凯伦 Prism Arc 18K玫瑰金 手镯 case_conflict"}, "unverifiable", None, None),
    ]
    for cl_name, cl in (("empty", empty_client), ("adv9b", adv_client)):
        for rid, ds, item, exp_st, exp_val, exp_cid in series_cases:
            res = asyncio.run(
                run_single_v4(
                    compiled=compiled,
                    record={"recordId": f"{rid}_{cl_name}", "sourceDataset": ds, "item": item, "images": []},
                    model_client=cl,
                    allow_visual_routing=False,
                )
            )
            ser = res["attributes"]["series"]
            assert ser["status"] == exp_st, f"{rid}_{cl_name}: status {ser}"
            assert ser["value"] == exp_val, f"{rid}_{cl_name}: value {ser}, exp {exp_val}"
            if exp_cid is not None:
                assert ser.get("conceptId") == exp_cid, f"{rid}_{cl_name}: cid {ser.get('conceptId')} != {exp_cid}"

    # Verify official tools/attr_eval scorer grades all 3 target cells at 1.0 with zero OOV
    def _gslot(attr: str, val: str, cat: str, brand_cid: str | None = None) -> GoldSlot:
        if val == "MISSING":
            return GoldSlot(status="missing", evidence_type="none")
        lr = lex.lookup(attr, val, category=cat, brand_concept_id=brand_cid)
        assert lr.matched and lr.concept_id, f"Gold lookup failed: {cat}.{attr}={val!r}"
        return GoldSlot(status="value", concept_id=lr.concept_id, evidence_type="text")

    eval_defs = [
        (
            {"recordId": "ev_hn1", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "title": "奥瑞拉 原装防尘袋 眼镜盒"}, "images": []},
            GoldRecord(record_id="ev_hn1", role="hard_negative", stratum="dev_hn", category_concept_id="cat_non_target", is_hard_negative=True, attributes={}),
        ),
        (
            {"recordId": "ev_w1", "sourceDataset": "lxa_market_products", "item": {"category_name": "腕表", "brand_name": "Solstice/索尔", "title": "索尔 远航 腕表 蓝色 WT-1001"}, "images": []},
            GoldRecord(record_id="ev_w1", role="positive", stratum="腕表", category_concept_id="cat_watch", attributes={"brand": _gslot("brand", "索尔", "腕表"), "dial_color": _gslot("dial_color", "蓝色", "腕表")}),
        ),
        (
            {"recordId": "ev_w2", "sourceDataset": "std_sku_products", "item": {"category_name": "腕表", "brand_name": "Vesper/维斯珀", "title": "维斯珀 纪年型 精钢表壳 绿色陶瓷表圈 41mm 腕表"}, "images": []},
            GoldRecord(record_id="ev_w2", role="positive", stratum="腕表", category_concept_id="cat_watch", attributes={"brand": _gslot("brand", "维斯珀", "腕表"), "dial_color": _gslot("dial_color", "MISSING", "腕表")}),
        ),
        (
            {"recordId": "ev_j1", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 玫瑰金蓝色 耳环"}, "images": []},
            GoldRecord(record_id="ev_j1", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "奥瑞拉", "首饰/饰品"), "material": _gslot("material", "MISSING", "首饰/饰品"), "metal": _gslot("metal", "MISSING", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j2", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "首饰", "brand_name": "Nordic/诺迪", "title": "诺迪 小牛皮 编织手链 铜/镀金/树脂,皮"}, "images": []},
            GoldRecord(record_id="ev_j2", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "诺迪", "首饰/饰品"), "material": _gslot("material", "铜", "首饰/饰品"), "metal": _gslot("metal", "MISSING", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j3", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Aurelia/奥瑞拉", "title": "奥瑞拉 Lumina星光系列 18K黄金 白贝母 项链"}, "images": []},
            GoldRecord(record_id="ev_j3", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "奥瑞拉", "首饰/饰品"), "series": _gslot("series", "LUMINA", "首饰/饰品", "brand_aurelia"), "material": _gslot("material", "贵金属", "首饰/饰品"), "metal": _gslot("metal", "18K黄金", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j4", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Vesper/维斯珀", "title": "维斯珀 1900系列 925银 Forge 系列 项链"}, "images": []},
            GoldRecord(record_id="ev_j4", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "维斯珀", "首饰/饰品"), "series": _gslot("series", "1900 FORGE", "首饰/饰品", "brand_vesper"), "material": _gslot("material", "银", "首饰/饰品"), "metal": _gslot("metal", "925银", "首饰/饰品")}),
        ),
    ]
    golds: list[GoldRecord] = []
    pred_map: dict[str, Any] = {}
    for rec, gold in eval_defs:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record=rec,
                model_client=adv_client,
                allow_visual_routing=False,
            )
        )
        pred_map[rec["recordId"]] = validate_prediction_record(result_to_prediction_record(res))
        golds.append(gold)
    report = evaluate_suite(lexicon=lex, gold_records=golds, predictions=pred_map, min_support=1)
    assert report["metrics"]["A1"]["status"] == "pass"
    assert report["metrics"]["A2"]["cells"]["首饰/饰品.material"]["rate"] == 1.0
    assert report["metrics"]["A2"]["cells"]["首饰/饰品.series"]["rate"] == 1.0
    assert report["metrics"]["A3"]["cells"]["腕表.dial_color"]["rate"] == 1.0
    assert report["metrics"]["A2"]["cells"]["首饰/饰品.material"]["errors"] == 0
    assert report["metrics"]["A2"]["cells"]["首饰/饰品.series"]["errors"] == 0
    assert all(c["oov_errors"] == 0 for c in report["metrics"]["A2"]["cells"].values())


# =============================================================================
# 4B Unavailable Fallback Guard & Clock Diameter Unit Threshold Tests
# =============================================================================


def test_v4_missing_4b_never_falls_back_to_9b_and_reports_truthful_calls(tmp_path: Path) -> None:
    """When 4B is unavailable, ambiguous routing MUST output A11 FAILED (0x 4B, 0x 9B) and never fall back to 9B."""
    from product_intel.offline_eval import run_offline_eval_v4
    from product_intel.v4_engine import run_batch_v4

    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    ambiguous_rec = {
        "recordId": "amb_no_4b",
        "sourceDataset": "std_sku_products",
        "item": {"category_name": "首饰", "parent_category_name": "饰品", "brand_name": "Aurelia", "model": "AX-9001", "title": "Aurelia AX-9001"},
        "images": [],
    }

    # 1. All 3 forms of unavailable 4B (disabled / empty baseUrl / empty model) -> FAILED with 0 LLM calls
    unavail_variants = [
        {"enabled": False, "baseUrl": "http://mock.v4.local/v1", "model": "mock-4b"},
        {"enabled": True, "baseUrl": "", "model": "mock-4b"},
        {"enabled": True, "baseUrl": "http://mock.v4.local/v1", "model": ""},
    ]
    for idx, adv_override in enumerate(unavail_variants):
        settings = _make_v4_settings()
        settings["advancedModel"] = {**settings["advancedModel"], **adv_override}
        transport = MockModelTransport()
        client = ModelClient(settings=settings, transport=transport)
        res = asyncio.run(run_single_v4(compiled=compiled, record=ambiguous_rec, model_client=client, allow_visual_routing=False))
        assert res["status"] == "failed", f"variant {idx}: expected failed"
        assert res["category"] == "FAILED"
        assert res["failedStep"] == "route"
        assert res["errorType"] == "secondary_model_unavailable"
        assert transport.call_count == 0, f"variant {idx}: 9B must never be called when 4B is unavailable"
        assert res["calls"] == {
            "calls9bText": 0,
            "calls9bVisual": 0,
            "calls4b": 0,
            "calls4bText": 0,
            "calls4bImage": 0,
        }
        pred = result_to_prediction_record(res)
        assert pred["item_status"] == "FAILED"
        assert pred["category"] == "FAILED"
        assert pred["attributes"] == {}
        assert pred["groups"] == {}
        assert validate_v4_prediction_record(pred) == []

    # 2. Mixed batch with 4B unavailable: CPU-routed records still succeed (<=1x 9B, 0x 4B); ambiguous fails cleanly
    settings_no4b = _make_v4_settings()
    settings_no4b["advancedModel"]["enabled"] = False
    seen_models: list[str] = []

    def _recording_9b_only(body: dict[str, Any], _n: int) -> httpx.Response:
        seen_models.append(str(body.get("model") or ""))
        rf = body.get("response_format") or {}
        props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        assert "saleObject" not in props, "Route schema must never be dispatched to primary 9B model!"
        out = {
            k: ({"source_field": "", "span": "", "values": []} if "values" in ((v.get("properties") or {}) if isinstance(v, dict) else {}) else {"source_field": "", "span": "", "value": None})
            for k, v in props.items()
        }
        return _json_completion_response(out)

    batch_transport = MockModelTransport(fault_injector=_recording_9b_only)
    batch_client = ModelClient(settings=settings_no4b, transport=batch_transport)
    batch_records = [
        {"recordId": "b_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "Aurelia", "title": "奥瑞拉 黑色 小牛皮 单肩包"}, "images": []},
        {"recordId": "b_clock", "sourceDataset": "std_sku_products", "item": {"category_name": "腕表", "title": "索尔 空气钟 座钟 CLK-901"}, "images": []},
        ambiguous_rec,
    ]
    batch_out = asyncio.run(
        run_batch_v4(compiled=compiled, records=batch_records, model_client=batch_client, concurrency=2, allow_visual_routing=False)
    )
    assert batch_out["succeededItems"] == 2
    assert batch_out["failedItems"] == 1
    assert batch_transport.call_count == 1
    assert len(seen_models) == 1
    assert batch_out["callStats"]["calls4bTotal"] == 0
    assert batch_out["callStats"]["calls4bText"] == 0
    assert batch_out["callStats"]["calls4bImage"] == 0
    assert batch_out["callStats"]["calls9bText"] == 1
    assert batch_out["callStats"]["calls9bTotal"] == 1

    # Also verify run_offline_eval_v4(use_secondary=False) reports truthful 0 4B calls & FAILED status
    eval_records = [
        {"id": "ev_b_bag", "datasetName": "lxa_market_products", "payload": {"category_name": "箱包", "brand_name": "Aurelia", "title": "奥瑞拉 黑色 小牛皮 单肩包"}, "images": []},
        {"id": "ev_b_amb", "datasetName": "std_sku_products", "payload": {"category_name": "首饰", "parent_category_name": "饰品", "brand_name": "Aurelia", "model": "AX-9001", "title": "Aurelia AX-9001"}, "images": []},
    ]
    eval_rep = asyncio.run(
        run_offline_eval_v4(
            records=eval_records,
            mode="mock",
            use_secondary=False,
            include_images=False,
            concurrency=2,
        )
    )
    assert eval_rep["summary"]["succeededRecords"] == 1
    assert eval_rep["summary"]["failedRecords"] == 1
    assert eval_rep["callStats"]["calls4bTotal"] == 0
    assert eval_rep["callStats"]["calls9bTotal"] == 1

    # 3. Truthful call stats when route fails BEFORE 4B call (image_fetch_failed) vs DURING 4B call (HTTP 503)
    img_fail_rec = {
        "recordId": "amb_img_fail",
        "sourceDataset": "std_sku_products",
        "item": {"category_name": "首饰", "parent_category_name": "饰品", "brand_name": "Aurelia", "model": "AX-9002", "title": "Aurelia AX-9002"},
        "images": ["http://img.offline.local/missing.png"],
    }
    llm_t_pre = MockModelTransport()
    client_with_4b = ModelClient(settings=_make_v4_settings(), transport=llm_t_pre)
    failing_img_transport = httpx.MockTransport(lambda req: httpx.Response(503, text="img down", request=req))
    res_img_fail = asyncio.run(
        run_batch_v4(
            compiled=compiled,
            records=[img_fail_rec],
            model_client=client_with_4b,
            allow_visual_routing=True,
            image_transport=failing_img_transport,
            strict_image_faults=True,
        )
    )
    item_img_fail = res_img_fail["items"][0]
    assert item_img_fail["status"] == "failed"
    assert item_img_fail["errorType"] == "image_fetch_failed"
    assert item_img_fail["calls"]["calls4b"] == 0
    assert item_img_fail["calls"]["calls4bImage"] == 0
    assert item_img_fail["calls"]["calls9bText"] == 0
    assert llm_t_pre.call_count == 0

    llm_t_503 = MockModelTransport(fault_injector=lambda _b, _n: httpx.Response(503, text="4b down"))
    client_503 = ModelClient(settings=_make_v4_settings(), transport=llm_t_503)
    res_4b_503 = asyncio.run(run_single_v4(compiled=compiled, record=ambiguous_rec, model_client=client_503, allow_visual_routing=False))
    assert res_4b_503["status"] == "failed"
    assert res_4b_503["failedStep"] == "route"
    assert res_4b_503["calls"]["calls4b"] == 1
    assert res_4b_503["calls"]["calls4bText"] == 1
    assert res_4b_503["calls"]["calls9bText"] == 0
    assert llm_t_503.call_count == 1


def test_v4_routing_clock_diameter_threshold_requires_explicit_mm_or_cm_unit() -> None:
    """R1.2 auxiliary clock threshold (>75mm) MUST trigger ONLY with explicit mm/cm length units."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    binding_watch = compiled.bindings_by_dataset["xbiao_watch_products"]

    # 1. Config declares R1.2 basis, requireExplicitUnit=True, no defaultUnit, and strictly mm/cm conversions
    thresh_rules = compiled.route_config.get("terminalFieldThresholds") or []
    assert len(thresh_rules) >= 1
    clock_rule = thresh_rules[0]
    assert "R1.2" in str(clock_rule.get("basis") or "")
    assert "辅助信号" in str(clock_rule.get("basis") or "")
    assert clock_rule.get("requireExplicitUnit") is True
    assert not clock_rule.get("defaultUnit")
    assert set((clock_rule.get("unitConversions") or {}).keys()) == {"mm", "毫米", "cm", "厘米"}
    assert "case_diameter_mm" not in (clock_rule.get("fields") or [])

    def _route_watch_item(item: dict[str, Any]) -> dict[str, Any]:
        rec = {"recordId": "chk_u", "sourceDataset": "xbiao_watch_products", "item": item, "images": []}
        ft, nkv, _ = extract_record_fields(rec, binding_watch)
        return route_cpu(compiled, rec, ft, nkv, binding_watch)

    # 2. Explicit mm/cm values > 75mm -> trigger 非主品类 (cpu_watch_oversized_diameter_clock)
    positive_diameters = [
        {"case_diameter_raw": "135mm"},
        {"case_diameter_raw": "135 mm"},
        {"case_diameter_raw": "135毫米"},
        {"case_diameter_raw": "13.5cm"},
        {"case_diameter_raw": "13.5 厘米"},
        {"case_diameter_raw": "12×15cm"},
        {"case_diameter_raw": "12 x 15 厘米"},
        {"case_diameter_raw": "长12 × 高15 cm"},
        {"raw_specs": {"表径": "140毫米"}},
        {"raw_specs": {"表壳直径": "14cm"}},
    ]
    for extra in positive_diameters:
        item = {"brand_name": "Solstice", "movement_type": "机械", "title": "Solstice 机械计时器", **extra}
        r = _route_watch_item(item)
        assert r["resolved"] is True and r["category"] == "非主品类", f"Expected 非主品类 for {extra}, got {r}"
        assert r["reason"] == "cpu_watch_oversized_diameter_clock"

    # 3. Normal watch diameters (<= 75mm) -> stay 腕表
    for diam in ("40mm", "4.2cm", "40×46mm", "75mm"):
        item = {"brand_name": "Solstice", "movement_type": "自动机械", "case_material": "精钢", "case_diameter_raw": diam, "title": f"Solstice 自动机械腕表 {diam}"}
        r = _route_watch_item(item)
        assert r["resolved"] is True and r["category"] == "腕表", f"Normal diameter {diam} should stay 腕表, got {r}"

    # 4. Unitless, weight, meter, or invalid-unit values -> MUST NOT trigger clock threshold!
    non_trigger_cases = [
        {"case_diameter_raw": "135"},
        {"case_diameter_raw": 135},
        {"case_diameter_raw": "120×150"},
        {"case_diameter_raw": "约 135"},
        {"case_diameter_raw": "135g"},
        {"case_diameter_raw": "135 g"},
        {"case_diameter_raw": "135克"},
        {"case_diameter_raw": "1.5kg"},
        {"case_diameter_raw": "200mg"},
        {"case_diameter_raw": "200毫克"},
        {"case_diameter_raw": "100m"},
        {"case_diameter_raw": "100米"},
        {"case_diameter_raw": "135mmHg"},
        {"case_diameter_raw": "135cm2"},
        {"case_diameter_raw": "40mm, 135g"},
        {"case_diameter_raw": "40mm 重135克"},
        {"case_diameter_raw": "40mm / 135克"},
        {"case_diameter_raw": "135g x 40mm"},
        {"case_diameter_raw": "40mm 135"},
        {"raw_specs": {"表径": "135克"}},
        {"raw_specs": {"表径": "135"}},
        {"case_diameter_mm": 135.0},
    ]
    for extra in non_trigger_cases:
        item = {"brand_name": "Solstice", "movement_type": "自动机械", "case_material": "精钢", "title": "Solstice 自动机械腕表", **extra}
        r = _route_watch_item(item)
        assert r["reason"] != "cpu_watch_oversized_diameter_clock", f"Must NOT trigger clock threshold for {extra}, got {r}"
        assert r["category"] == "腕表", f"Expected 腕表 for {extra}, got {r}"


def test_v4_cpu_extraction_deterministic_across_pythonhashseed() -> None:
    """V4 CPU normalization & extraction must be byte-for-byte invariant across PYTHONHASHSEED values."""
    import os
    import subprocess
    import sys

    worker_code = """
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from product_intel.v4_engine import _compact_v4_semantic_result
from product_intel.v4_export import result_to_prediction_record
from product_intel.v4_extractor import extract_branch_attributes_v4
from product_intel.v4_profile import DEFAULT_V4_PROFILE_DIR, compile_v4_bundle, load_v4_bundle_from_dir
from product_intel.v4_router import extract_record_fields, route_cpu


class _NullCpuModelClient:
    async def chat_completion(self, **kwargs):
        return SimpleNamespace(parsedJson={}, model="cpu-null", latencyMs=0.0, usage={})


compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
binding = compiled.bindings_by_dataset["std_sku_products"]
null_client = _NullCpuModelClient()

cases = [
    # 1. Multiple precious metals (coexisting metals & same-concept aliases)
    ("首饰/饰品", "metal_pt_gold", {"title": "奥瑞拉 手镯 铂金950 18K黄金 XX0001"}),
    ("首饰/饰品", "metal_gold_pt", {"title": "奥瑞拉 手镯 18K黄金 铂金950 XX0001"}),
    ("首饰/饰品", "metal_18k_wg_yg", {"title": "奥瑞拉 18K白金 手镯 18K黄金 XX0002", "material_name": "18K金"}),
    ("首饰/饰品", "metal_18k_yg_wg", {"title": "奥瑞拉 18K黄金 手镯 18K白金 XX0002", "material_name": "18K金"}),
    ("首饰/饰品", "metal_18k_red_wg", {"title": "奥瑞拉 手镯 18K红金/18K白金 XX0003", "material_name": "18K金"}),
    ("首饰/饰品", "metal_pt_syn", {"title": "奥瑞拉 手镯 Pt950 铂金950 XX0004", "material_name": "铂金"}),
    ("首饰/饰品", "metal_gold_case", {"title": "奥瑞拉 手镯 铂金950 18K黄金 XX0005", "material_name": "黄金"}),
    ("腕表", "watch_metal_pt_gold", {"title": "维斯珀 腕表 铂金950 18K黄金 XX0006", "case_material": "金属"}),
    ("腕表", "watch_metal_gold_pt", {"title": "维斯珀 腕表 18K黄金 铂金950 XX0006", "case_material": "金属"}),
    # 2. Multiple gemstones
    ("首饰/饰品", "gem_ruby_sapphire", {"title": "奥瑞拉 项链 红宝石 蓝宝石 XX0007"}),
    ("首饰/饰品", "gem_sapphire_ruby", {"title": "奥瑞拉 项链 蓝宝石 红宝石 XX0007"}),
    ("首饰/饰品", "gem_struct_delim", {"title": "奥瑞拉 项链 吊坠 XX0008", "properties_map": {"宝石": "祖母绿/蓝宝石"}, "properties_text": "宝石:祖母绿/蓝宝石"}),
    # 3. Multiple materials
    ("箱包", "bag_mat_calf_goat", {"title": "索尔 托特包 小牛皮 山羊皮 XX0009", "material_name": "皮革"}),
    ("箱包", "bag_mat_goat_calf", {"title": "索尔 托特包 山羊皮 小牛皮 XX0009", "material_name": "皮革"}),
    ("腕表", "watch_steel_316_904", {"title": "维斯珀 腕表 316L精钢 904L精钢 XX0010", "case_material": "精钢"}),
    ("腕表", "watch_steel_904_316", {"title": "维斯珀 腕表 904L精钢 316L精钢 XX0010", "case_material": "精钢"}),
    ("服装", "apparel_mat_silk_velvet", {"title": "维斯珀 衬衫 桑蚕丝 天鹅绒 XX0011", "material_name": "织物"}),
    ("服装", "apparel_mat_velvet_silk", {"title": "维斯珀 衬衫 天鹅绒 桑蚕丝 XX0011", "material_name": "织物"}),
    # 4. Multiple colors
    ("箱包", "bag_color_black_blue", {"title": "索尔 托特包 黑色 帆布 蓝色 XX0012"}),
    ("箱包", "bag_color_blue_black", {"title": "索尔 托特包 蓝色 帆布 黑色 XX0012"}),
    ("箱包", "bag_color_slash_multi", {"title": "索尔 托特包 黑色/白色 XX0013"}),
]


async def _run_all():
    out = {}
    for cat, case_id, item in cases:
        rec = {"recordId": case_id, "sourceDataset": "std_sku_products", "item": item, "images": []}
        ft, nkv, _ = extract_record_fields(rec, binding)
        route_res = route_cpu(compiled, rec, ft, nkv, binding)
        branch = compiled.branches_by_category[cat]
        ext_res = await extract_branch_attributes_v4(
            compiled=compiled,
            branch=branch,
            record=rec,
            field_texts=ft,
            nested_kv=nkv,
            binding=binding,
            model_client=null_client,
        )
        item_res = {
            "recordId": case_id,
            "status": "ok",
            "category": cat,
            "attributes": ext_res["attributes"],
            "groups": {},
            "calls": {"calls9bText": 0, "calls9bVisual": 0, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
            "trace": {"route": route_res},
        }
        out[case_id] = {
            "semantic": _compact_v4_semantic_result(item_res),
            "prediction": result_to_prediction_record(item_res),
        }
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))


asyncio.run(_run_all())
"""

    seeds = ("1", "42", "999", "20261213")
    outputs: dict[str, str] = {}
    repo_root = Path(__file__).resolve().parents[1]
    for seed in seeds:
        env = dict(os.environ, PYTHONHASHSEED=seed)
        proc = subprocess.run(
            [sys.executable, "-c", worker_code],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs[seed] = proc.stdout.strip()

    baseline_raw = outputs[seeds[0]]
    for seed in seeds[1:]:
        assert outputs[seed] == baseline_raw, f"PYTHONHASHSEED={seed} diverged from seed={seeds[0]}"

    data = json.loads(baseline_raw)

    def _slot(case_id: str, attr_code: str) -> dict[str, Any]:
        return data[case_id]["semantic"]["attributes"][attr_code]

    # Verify earliest-in-text selection AND conceptId / value / parsedValue / rawValue consistency
    assert _slot("metal_pt_gold", "metal")["value"] == "950铂金"
    assert _slot("metal_pt_gold", "metal")["conceptId"] == "mat_pt950"
    assert _slot("metal_pt_gold", "metal")["parsedValue"] == "950铂金"
    assert _slot("metal_pt_gold", "metal")["rawValue"] == "950铂金"

    assert _slot("metal_gold_pt", "metal")["value"] == "18K黄金"
    assert _slot("metal_gold_pt", "metal")["conceptId"] == "mat_18k_yellow_gold"
    assert _slot("metal_gold_pt", "metal")["parsedValue"] == "18K黄金"
    assert _slot("metal_gold_pt", "metal")["rawValue"] == "18K黄金"

    assert _slot("metal_18k_wg_yg", "metal")["value"] == "18K白金"
    assert _slot("metal_18k_wg_yg", "metal")["conceptId"] == "mat_18k_white_gold"
    assert _slot("metal_18k_wg_yg", "metal")["rawValue"] == "18K白金"
    assert _slot("metal_18k_wg_yg", "metal")["parsedValue"] == "18K白金"

    assert _slot("metal_18k_yg_wg", "metal")["value"] == "18K黄金"
    assert _slot("metal_18k_yg_wg", "metal")["conceptId"] == "mat_18k_yellow_gold"
    assert _slot("metal_18k_yg_wg", "metal")["rawValue"] == "18K黄金"
    assert _slot("metal_18k_yg_wg", "metal")["parsedValue"] == "18K黄金"

    assert _slot("metal_18k_red_wg", "metal")["value"] == "18K玫瑰金"
    assert _slot("metal_18k_red_wg", "metal")["conceptId"] == "mat_18k_rose_gold"
    assert _slot("metal_18k_red_wg", "metal")["rawValue"] == "18K红金"
    assert _slot("metal_18k_red_wg", "metal")["parsedValue"] == "18K玫瑰金"

    assert _slot("metal_pt_syn", "metal")["value"] == "950铂金"
    assert _slot("metal_pt_syn", "metal")["conceptId"] == "mat_pt950"
    assert _slot("metal_pt_syn", "metal")["rawValue"] == "Pt950"
    assert _slot("metal_pt_syn", "metal")["parsedValue"] == "950铂金"

    assert _slot("metal_gold_case", "metal")["value"] == "18K黄金"
    assert _slot("metal_gold_case", "metal")["conceptId"] == "mat_18k_yellow_gold"
    assert _slot("metal_gold_case", "metal")["rawValue"] == "18K黄金"
    assert _slot("metal_gold_case", "metal")["parsedValue"] == "18K黄金"

    assert _slot("watch_metal_pt_gold", "case_material")["value"] == "950铂金"
    assert _slot("watch_metal_pt_gold", "case_material")["conceptId"] == "mat_pt950"
    assert _slot("watch_metal_pt_gold", "case_material")["rawValue"] == "铂金950"

    assert _slot("watch_metal_gold_pt", "case_material")["value"] == "18K黄金"
    assert _slot("watch_metal_gold_pt", "case_material")["conceptId"] == "mat_18k_yellow_gold"
    assert _slot("watch_metal_gold_pt", "case_material")["rawValue"] == "18K黄金"

    # Gemstones
    assert _slot("gem_ruby_sapphire", "gemstone")["value"] == "红宝石"
    assert _slot("gem_ruby_sapphire", "gemstone")["conceptId"] == "gem_ruby"
    assert _slot("gem_sapphire_ruby", "gemstone")["value"] == "蓝宝石"
    assert _slot("gem_sapphire_ruby", "gemstone")["conceptId"] == "gem_sapphire"
    assert _slot("gem_struct_delim", "gemstone")["value"] == "祖母绿"
    assert _slot("gem_struct_delim", "gemstone")["conceptId"] == "gem_emerald"
    assert _slot("gem_struct_delim", "gemstone")["parsedValue"] == "祖母绿"

    # Materials
    assert _slot("bag_mat_calf_goat", "material")["value"] == "小牛皮"
    assert _slot("bag_mat_calf_goat", "material")["conceptId"] == "mat_calfskin"
    assert _slot("bag_mat_goat_calf", "material")["value"] == "山羊皮"
    assert _slot("bag_mat_goat_calf", "material")["conceptId"] == "mat_goatskin"
    assert _slot("watch_steel_316_904", "case_material")["value"] == "316L精钢"
    assert _slot("watch_steel_316_904", "case_material")["conceptId"] == "mat_316l_steel"
    assert _slot("watch_steel_904_316", "case_material")["value"] == "904L精钢"
    assert _slot("watch_steel_904_316", "case_material")["conceptId"] == "mat_904l_steel"
    assert _slot("apparel_mat_silk_velvet", "material")["value"] == "桑蚕丝"
    assert _slot("apparel_mat_silk_velvet", "material")["conceptId"] == "mat_mulberry_silk"
    assert _slot("apparel_mat_velvet_silk", "material")["value"] == "丝绒"
    assert _slot("apparel_mat_velvet_silk", "material")["conceptId"] == "mat_velvet"
    assert _slot("apparel_mat_velvet_silk", "material")["rawValue"] == "天鹅绒"
    assert _slot("apparel_mat_velvet_silk", "material")["parsedValue"] == "丝绒"

    # Colors
    assert _slot("bag_color_black_blue", "color")["value"] == "黑色"
    assert _slot("bag_color_black_blue", "color")["conceptId"] == "color_black"
    assert _slot("bag_color_blue_black", "color")["value"] == "蓝色"
    assert _slot("bag_color_blue_black", "color")["conceptId"] == "color_blue"
    assert _slot("bag_color_slash_multi", "color")["value"] == "拼色"
    assert _slot("bag_color_slash_multi", "color")["conceptId"] == "color_multicolor"

    # Cross-check: exported prediction value, slot conceptId, parsedValue, and rawValue agree for every case
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    lex = compiled.lexicon
    assert lex is not None
    for case_id, payload in data.items():
        cat = payload["semantic"]["category"]
        branch = compiled.branches_by_category[cat]
        pred_attrs = payload["prediction"]["attributes"]
        for attr_code, slot in payload["semantic"]["attributes"].items():
            if slot.get("status") != "ok":
                continue
            assert pred_attrs[attr_code] == slot["value"], f"{case_id}.{attr_code} prediction mismatch"
            if slot.get("source") == "derived" or not slot.get("conceptId"):
                continue
            pv = slot.get("parsedValue")
            if isinstance(pv, dict) and "category" in pv:
                assert pv["category"] == slot["value"], f"{case_id}.{attr_code} parsedValue category mismatch"
            elif isinstance(pv, str):
                assert pv == slot["value"], f"{case_id}.{attr_code} parsedValue mismatch"
            attr_def = branch.effective_attrs_by_code.get(attr_code) or {}
            lex_pol = dict((attr_def.get("parseConfig") or {}).get("lexiconResolvePolicy") or {})
            if isinstance(slot.get("rawValue"), str) and slot["rawValue"].strip():
                raw_hit = lex.resolve_phrase(attr_code, slot["rawValue"], category=cat, policy=lex_pol)
                if raw_hit.matched:
                    assert raw_hit.concept_id == slot["conceptId"], (
                        f"{case_id}.{attr_code}: rawValue {slot['rawValue']!r} resolved to {raw_hit.concept_id}, "
                        f"expected {slot['conceptId']}"
                    )


def test_v4_cpu_candidate_consistency_and_same_position_tiebreak() -> None:
    """Span-override normalization & helper ordering must keep conceptId, rawValue, and parsedValue from one candidate."""
    from product_intel.v4_extractor import _normalize_slot_with_lexicon

    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    lex = compiled.lexicon
    assert lex is not None

    j_branch = compiled.branches_by_category["首饰/饰品"]

    # 1. preferSpanFirstListedOnComposite override: rawValue & parsedValue must switch to the winning candidate
    mat_attr = j_branch.effective_attrs_by_code["material"]
    slot_comp = {
        "code": "material",
        "status": "ok",
        "rawValue": "小牛皮",
        "value": "小牛皮",
        "values": ["小牛皮"],
        "parsedValue": "小牛皮",
        "source": "text",
        "sourceField": "title",
        "span": "陶瓷 小牛皮",
    }
    norm_comp = _normalize_slot_with_lexicon(compiled, "首饰/饰品", mat_attr, slot_comp)
    assert norm_comp["status"] == "ok"
    assert norm_comp["conceptId"] == "mat_ceramic"
    assert norm_comp["value"] == "陶瓷"
    assert norm_comp["parsedValue"] == "陶瓷"
    assert norm_comp["rawValue"] == "陶瓷"
    assert lex.resolve_phrase("material", norm_comp["rawValue"], category="首饰/饰品").concept_id == norm_comp["conceptId"]

    # 2. Descendant span override: coarse value refined via composite span must align rawValue & parsedValue
    metal_attr = j_branch.effective_attrs_by_code["metal"]
    slot_desc = {
        "code": "metal",
        "status": "ok",
        "rawValue": "铂金",
        "value": "铂金",
        "values": ["铂金"],
        "parsedValue": "铂金",
        "source": "text",
        "sourceField": "title",
        "span": "铂金950 18K黄金",
    }
    norm_desc = _normalize_slot_with_lexicon(compiled, "首饰/饰品", metal_attr, slot_desc)
    assert norm_desc["status"] == "ok"
    assert norm_desc["conceptId"] == "mat_pt950"
    assert norm_desc["value"] == "950铂金"
    assert norm_desc["parsedValue"] == "950铂金"
    assert norm_desc["rawValue"] == "950铂金"
    assert lex.resolve_phrase("metal", norm_desc["rawValue"], category="首饰/饰品").concept_id == norm_desc["conceptId"]

    # 3. Deterministic helper outputs (no set-order dependence)
    raw_surfs_a = lex.attr_raw_surfaces(["metal", "gemstone"])
    raw_surfs_b = lex.attr_raw_surfaces(["metal", "gemstone"])
    assert raw_surfs_a == raw_surfs_b
    assert list(raw_surfs_a) == sorted(raw_surfs_a, key=lambda s: (-len(s), s))


def _make_override_9b_transport(
    slot_overrides: dict[str, dict[str, Any]],
    *,
    route_category: str = "箱包",
) -> MockModelTransport:
    """Return a mock transport where 9B returns empty slots except explicit per-slot overrides."""

    def _handler(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = body.get("response_format") or {}
        schema_name = str((rf.get("json_schema") or {}).get("name") or "")
        if schema_name == "v4_route_classification":
            payload: dict[str, Any] = {
                "saleObject": route_category,
                "evidence": route_category,
                "relation": "whole_product",
                "category": route_category,
                "textImageConflict": False,
                "confidence": "high",
            }
        else:
            props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
            payload = {}
            for k, v in props.items():
                if k in slot_overrides:
                    payload[k] = slot_overrides[k]
                elif "values" in (v.get("properties") or {}):
                    payload[k] = {"source_field": "", "span": "", "values": []}
                else:
                    payload[k] = {"source_field": "", "span": "", "value": None}
        return httpx.Response(
            200,
            json={
                "model": "mock-9b",
                "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            },
        )

    return MockModelTransport(fault_injector=_handler)


def _build_general_rules_fixture_lexicon(tmp_path: Path) -> Path:
    """Build a valid v3 lexicon fixture extended strictly with fictional brands, series, and materials."""
    import hashlib
    import shutil

    src_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    dst_dir = tmp_path / "general_rules_fixture_v3"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("open_value_rules.json", "normalization_and_rules.json", "conventions_v3.md", "truth_schema_v3.json"):
        shutil.copy2(src_dir / fname, dst_dir / fname)

    concepts_doc = json.loads((src_dir / "concepts.json").read_text(encoding="utf-8"))
    manifest_doc = json.loads((src_dir / "manifest.json").read_text(encoding="utf-8"))
    all_cats = ["腕表", "箱包", "首饰/饰品", "服装", "鞋靴", "配饰"]
    mat_cats = ["箱包", "服装", "鞋靴", "配饰", "首饰/饰品"]

    def _nk(s: str) -> str:
        t = s.replace("®", "").strip().casefold()
        t = re.sub(r"\s+", " ", t)
        t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])", "", t)
        t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", t)
        return t

    def _make_brand(cid: str, canonical: str, syns: list[str]) -> dict[str, Any]:
        entries = [{"surface": canonical, "normalized_key": _nk(canonical), "is_canonical": True}]
        for s in syns:
            entries.append({"surface": s, "normalized_key": _nk(s), "is_canonical": False})
        return {
            "concept_id": cid,
            "canonical_name": canonical,
            "synonyms": list(syns),
            "synonym_entries": entries,
            "coarse_category": canonical,
            "applicable_attrs": ["brand"],
            "applicable_categories": all_cats,
            "attr_category_scope": {"brand": all_cats},
            "parent_concept_id": None,
            "brand_scope": None,
            "requires_brand_scope": False,
            "export_global_key": True,
            "rule_refs": ["R9.4"],
        }

    def _make_series(
        cid: str,
        canonical: str,
        brand_cid: str,
        syns: list[str] | None = None,
        cats: list[str] | None = None,
    ) -> dict[str, Any]:
        eff_cats = list(cats or all_cats)
        eff_syns = list(syns or [])
        entries = [{"surface": canonical, "normalized_key": _nk(canonical), "is_canonical": True}]
        for s in eff_syns:
            entries.append({"surface": s, "normalized_key": _nk(s), "is_canonical": False})
        return {
            "concept_id": cid,
            "canonical_name": canonical,
            "synonyms": eff_syns,
            "synonym_entries": entries,
            "coarse_category": canonical,
            "applicable_attrs": ["series"],
            "applicable_categories": eff_cats,
            "attr_category_scope": {"series": eff_cats},
            "parent_concept_id": None,
            "brand_scope": [brand_cid],
            "requires_brand_scope": False,
            "export_global_key": True,
            "rule_refs": ["R6.1", "R6.2", "R6.3", "R6.4", "R9.2"],
        }

    def _make_material(
        cid: str,
        canonical: str,
        parent_cid: str | None,
        syns: list[str] | None = None,
    ) -> dict[str, Any]:
        eff_syns = list(syns or [])
        entries = [{"surface": canonical, "normalized_key": _nk(canonical), "is_canonical": True}]
        for s in eff_syns:
            entries.append({"surface": s, "normalized_key": _nk(s), "is_canonical": False})
        return {
            "concept_id": cid,
            "canonical_name": canonical,
            "synonyms": eff_syns,
            "synonym_entries": entries,
            "coarse_category": canonical,
            "applicable_attrs": ["material"],
            "applicable_categories": mat_cats,
            "attr_category_scope": {"material": mat_cats},
            "parent_concept_id": parent_cid,
            "brand_scope": None,
            "requires_brand_scope": False,
            "export_global_key": True,
            "rule_refs": ["R4.2"],
        }

    extra_brands = [
        _make_brand("brand_fx_solenne_varis", "SOLENNE VARIS/索伦", ["SOLENNE VARIS", "索伦"]),
        _make_brand("brand_fx_orion", "ORION/星穹", ["ORION", "星穹"]),
        _make_brand("brand_fx_orelia", "ORELIA/奥瑞拉", ["ORELIA", "奥瑞拉"]),
    ]
    extra_series = [
        _make_series("series_fx_sv_varis", "Varis", "brand_fx_solenne_varis", ["VARIS", "瓦里斯"], ["箱包"]),
        _make_series("series_fx_sv_solenne", "Solenne", "brand_fx_solenne_varis", ["SOLENNE"], ["箱包"]),
        _make_series("series_fx_sv_velora", "Velora", "brand_fx_solenne_varis", [], ["箱包"]),
        _make_series("series_fx_sv_velora_varis", "Velora Varis", "brand_fx_solenne_varis", [], ["箱包"]),
        _make_series("series_fx_orion_t", "ORION T", "brand_fx_orion", [], ["首饰/饰品", "箱包"]),
        _make_series("series_fx_lady_orion", "Lady ORION", "brand_fx_orion", [], ["箱包"]),
        _make_series("series_fx_orion_orion", "ORION ORION", "brand_fx_orion", [], ["首饰/饰品", "箱包"]),
    ]
    extra_materials = [
        # Defect 3 fixture: sibling grained leather vs ABC-prefixed child leather (100% fictional terms)
        _make_material("mat_fx_grained_leather", "星纹柔革", "mat_leather", []),
        _make_material("mat_fx_abc_leather", "ABC皮革", "mat_cowhide", ["ABC星纹柔革"]),
        # Defect 4 fixture: parent woven cloth vs unique brand/pattern-prefixed children & ambiguous pair
        _make_material("mat_fx_woven_cloth", "织布", None, []),
        _make_material("mat_fx_orelia_cloth", "奥瑞拉珠光涂层织布", "mat_fx_woven_cloth", []),
        _make_material("mat_fx_nebula_cloth", "星云微光织布", "mat_fx_woven_cloth", []),
        _make_material("mat_fx_ambig_cloth_a", "甲纹斜纹涂层织布", "mat_fx_woven_cloth", []),
        _make_material("mat_fx_ambig_cloth_b", "乙纹斜纹涂层织布", "mat_fx_woven_cloth", []),
    ]

    concepts_doc["concepts"].extend(extra_brands)
    concepts_doc["concepts"].extend(extra_series)
    concepts_doc["concepts"].extend(extra_materials)
    concepts_doc["counts_by_attr"]["brand"] += len(extra_brands)
    concepts_doc["counts_by_attr"]["series"] += len(extra_series)
    concepts_doc["counts_by_attr"]["material"] += len(extra_materials)
    concepts_doc["total_concepts"] = len(concepts_doc["concepts"])
    for m in extra_materials:
        if m["parent_concept_id"]:
            concepts_doc["hierarchy_edges"].append({"parent": m["parent_concept_id"], "child": m["concept_id"]})

    (dst_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False), encoding="utf-8")
    manifest_doc["counts_by_attr"]["brand"] = concepts_doc["counts_by_attr"]["brand"]
    manifest_doc["counts_by_attr"]["series"] = concepts_doc["counts_by_attr"]["series"]
    manifest_doc["counts_by_attr"]["material"] = concepts_doc["counts_by_attr"]["material"]
    manifest_doc["total_concepts"] = concepts_doc["total_concepts"]
    for fname, meta in manifest_doc["files"].items():
        meta["sha256"] = hashlib.sha256((dst_dir / fname).read_bytes()).hexdigest()
    (dst_dir / "manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return dst_dir


def test_v4_defect1_brand_words_excluded_from_series(tmp_path: Path) -> None:
    """Defect 1: Words inside the product's own brand name must never be extracted as series unless repeated outside."""
    fx_lex_dir = _build_general_rules_fixture_lexicon(tmp_path)
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    bundle["globalConfig"]["publicLexiconPath"] = str(fx_lex_dir)
    compiled = compile_v4_bundle(bundle)
    empty_client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # Positive cases (brand words must NOT be extracted as series -> MISSING)
    pos_cases = [
        # 1. Two-word brand prefix in title, empty 9B (brand_series_scan must skip both word 1 & word 2)
        ("d1_scan_two_word", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 单肩包 XS0012"}, empty_client),
        # 2. 9B cites 2nd word "VARIS" inside title brand prefix
        (
            "d1_9b_word2_title",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"series": {"source_field": "title", "span": "VARIS", "value": "Varis"}}),
            ),
        ),
        # 3. 9B cites full brand prefix as span while outputting 2nd word "Varis"
        (
            "d1_9b_full_brand_span",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"series": {"source_field": "title", "span": "SOLENNE VARIS", "value": "Varis"}}),
            ),
        ),
        # 4. 9B cites 1st word "SOLENNE" inside title brand prefix
        (
            "d1_9b_word1_title",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"series": {"source_field": "title", "span": "SOLENNE", "value": "Solenne"}}),
            ),
        ),
        # 5. 9B cites brand_name field directly
        (
            "d1_9b_brand_field",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"series": {"source_field": "brand_name", "span": "VARIS", "value": "Varis"}}),
            ),
        ),
        # 6. Bilingual CJK+Latin brand prefix & non-leading brand occurrence in title
        ("d1_bilingual_prefix", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "索伦 SOLENNE VARIS 单肩包 XS0012"}, empty_client),
        ("d1_mid_title_brand", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "女士 SOLENNE VARIS 单肩包 XS0012"}, empty_client),
    ]
    for rid, item, client in pos_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "lxa_market_products", "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert res["category"] == "箱包", f"{rid}: wrong category {res['category']}"
        assert res["attributes"]["series"]["status"] == "missing", f"{rid}: expected MISSING, got {res['attributes']['series']}"

    # Positive guard: brand word in title prefix must NOT cause false B3 series conflict or B2b sub-series corruption
    res_no_conflict = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d1_no_false_conflict",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "series_name": "Velora", "title": "SOLENNE VARIS 单肩包 XS0012"},
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_no_conflict["attributes"]["series"]["status"] == "ok"
    assert res_no_conflict["attributes"]["series"]["value"] == "Velora"

    # Negative cases (word repeated OUTSIDE brand name range or R6.3 brand-containing official series -> extracted)
    neg_cases = [
        # 2nd word repeated immediately after brand prefix
        ("d1_repeat_word2", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS Varis 单肩包 XS0012"}, empty_client, "Varis"),
        # 2nd word repeated later with 系列
        ("d1_repeat_word2_later", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 单肩包 Varis系列 XS0012"}, empty_client, "Varis"),
        # 1st word repeated outside brand prefix
        ("d1_repeat_word1", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS Solenne 单肩包 XS0012"}, empty_client, "Solenne"),
        # Chinese brand prefix + 2nd word outside brand prefix
        ("d1_cjk_brand_plus_word2", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "索伦 Varis 单肩包 XS0012"}, empty_client, "Varis"),
        # 9B extracts 2nd word when it genuinely repeats outside brand prefix
        (
            "d1_9b_repeat_word2",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS Varis 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"series": {"source_field": "title", "span": "Varis", "value": "Varis"}}),
            ),
            "Varis",
        ),
        # R6.3 protected brand-containing official series (strictly encloses single-word brand span)
        ("d1_r63_brand_t", {"category_name": "箱包", "brand_name": "ORION/星穹", "title": "ORION T 单肩包 XS0012"}, empty_client, "ORION T"),
        ("d1_r63_lady_brand", {"category_name": "箱包", "brand_name": "ORION/星穹", "title": "Lady ORION 单肩包 XS0012"}, empty_client, "Lady ORION"),
        ("d1_r63_double_brand", {"category_name": "箱包", "brand_name": "ORION/星穹", "title": "ORION ORION 单肩包 XS0012"}, empty_client, "ORION ORION"),
        # Explicit structured series_name outside brand_name field
        ("d1_structured_series", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "series_name": "Varis", "title": "SOLENNE VARIS 单肩包 XS0012"}, empty_client, "Varis"),
    ]
    for rid, item, client, exp_series in neg_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "lxa_market_products", "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["series"]["status"] == "ok", f"{rid}: expected ok ({exp_series}), got {res['attributes']['series']}"
        assert res["attributes"]["series"]["value"] == exp_series, f"{rid}: expected {exp_series}, got {res['attributes']['series']}"


def test_v4_defect2_composite_material_first_item_oov_missing() -> None:
    """Defect 2: R4.2 #2 unlabeled composite material whose first item is OOV must return MISSING, not fall through."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    lex = compiled.lexicon
    assert lex is not None
    bag_mat_pol = compiled.branches_by_category["箱包"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    shoe_mat_pol = compiled.branches_by_category["鞋靴"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    empty_client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Lexicon phrase resolution: first item OOV must NEVER fall through to 2nd/3rd item
    for raw_comp in (
        "奥瑞拉星纹织锦, 小牛皮",
        "奥瑞拉星纹织锦, 小牛皮, 织物",
        "奥瑞拉星纹织锦/小牛皮",
        "奥瑞拉星纹织锦、小牛皮",
        "奥瑞拉星纹织锦拼小牛皮",
        "奥瑞拉星纹织锦拼接小牛皮",
        "60%奥瑞拉星纹织锦, 40%小牛皮",
        "外层：奥瑞拉星纹织锦；内衬：小牛皮",
    ):
        hit = lex.resolve_phrase("material", raw_comp, category="箱包", policy=bag_mat_pol)
        assert not hit.matched, f"Expected OOV/MISSING for {raw_comp!r}, got {hit}"

    # 2. Negative cases: first item valid, non-composite modifiers, OR explicit primary/outer part label still resolves cleanly
    assert lex.resolve_phrase("material", "涂层帆布, 小牛皮", category="箱包", policy=bag_mat_pol).canonical_label == "涂层帆布"
    assert lex.resolve_phrase("material", "小牛皮拼山羊皮", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "拼色小牛皮", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "搭配小牛皮", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "外层：小牛皮；内衬：织物", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "内衬：织物；外层：小牛皮", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "内衬：织物，小牛皮", category="箱包", policy=bag_mat_pol).canonical_label == "小牛皮"
    assert lex.resolve_phrase("material", "橡胶鞋底 / 小羊皮鞋面", category="鞋靴", policy=shoe_mat_pol).canonical_label == "小羊皮"

    # 3. End-to-end extraction: structured composite with OOV first item -> MISSING (even when title has trim/lining)
    res_struct = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d2_struct_oov_first",
                "sourceDataset": "lxa_market_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "material_name": "奥瑞拉星纹织锦, 小牛皮",
                    "title": "SOLENNE VARIS 单肩包 小牛皮饰边 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_struct["attributes"]["material"]["status"] == "missing", f"Expected MISSING, got {res_struct['attributes']['material']}"

    # 4. End-to-end extraction: 9B cites composite span with OOV first item while outputting 2nd item -> MISSING
    client_9b_second = ModelClient(
        settings=_make_v4_settings(),
        transport=_make_override_9b_transport(
            {"material": {"source_field": "title", "span": "奥瑞拉星纹织锦, 小牛皮", "value": "小牛皮"}}
        ),
    )
    res_9b = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d2_9b_second_item",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "title": "SOLENNE VARIS 奥瑞拉星纹织锦, 小牛皮 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=client_9b_second,
            allow_visual_routing=False,
        )
    )
    assert res_9b["attributes"]["material"]["status"] == "missing", f"Expected MISSING, got {res_9b['attributes']['material']}"

    # 5. End-to-end negative: primary/outer layer still wins when lining is listed first
    res_outer = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d2_outer_wins",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "properties_map": {"材质": "内衬：织物；外层：小牛皮"},
                    "title": "SOLENNE VARIS 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_outer["attributes"]["material"]["status"] == "ok"
    assert res_outer["attributes"]["material"]["value"] == "小牛皮"


def test_v4_defect3_longer_specific_synonym_across_spaces(tmp_path: Path) -> None:
    """Defect 3: Longer specific synonym matched across R9.1-normalized whitespace wins over inner sibling/parent."""
    fx_lex_dir = _build_general_rules_fixture_lexicon(tmp_path)
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    bundle["globalConfig"]["publicLexiconPath"] = str(fx_lex_dir)
    compiled = compile_v4_bundle(bundle)
    lex = compiled.lexicon
    assert lex is not None
    bag_mat_pol = compiled.branches_by_category["箱包"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    empty_client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Direct lookup & phrase resolution with R9.1 whitespace normalization
    h_direct = lex.lookup("material", "ABC 星纹柔革", category="箱包")
    assert h_direct.matched and h_direct.concept_id == "mat_fx_abc_leather"
    h_phrase = lex.resolve_phrase("material", "索伦 ABC 星纹柔革 单肩包", category="箱包", policy=bag_mat_pol)
    assert h_phrase.matched and h_phrase.concept_id == "mat_fx_abc_leather"

    # 2. Coarse structured material ("皮革") + spaced child synonym in title (Post-pass 2.5(a) R9.1 refinement)
    res_refine = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d3_coarse_refine_spaced",
                "sourceDataset": "lxa_market_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "material_name": "皮革",
                    "title": "SOLENNE VARIS ABC 星纹柔革 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_refine["attributes"]["material"]["status"] == "ok"
    assert res_refine["attributes"]["material"]["conceptId"] == "mat_fx_abc_leather"
    assert res_refine["attributes"]["material"]["value"] == "ABC皮革"
    assert res_refine["attributes"]["material"]["span"] == "ABC 星纹柔革"

    # 3. Multiple spaces & CJK-internal space ("ABC  星纹 柔革")
    res_multi_sp = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d3_multi_space",
                "sourceDataset": "lxa_market_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "material_name": "皮革",
                    "title": "SOLENNE VARIS ABC  星纹 柔革 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_multi_sp["attributes"]["material"]["conceptId"] == "mat_fx_abc_leather"

    # 4. 9B extracts shorter inner sibling ("星纹柔革") -> upgraded to enclosing longer synonym ("ABC皮革")
    client_9b_short = ModelClient(
        settings=_make_v4_settings(),
        transport=_make_override_9b_transport(
            {"material": {"source_field": "title", "span": "星纹柔革", "value": "星纹柔革"}}
        ),
    )
    res_9b_short = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d3_9b_inner_sibling",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "title": "SOLENNE VARIS ABC 星纹柔革 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=client_9b_short,
            allow_visual_routing=False,
        )
    )
    assert res_9b_short["attributes"]["material"]["conceptId"] == "mat_fx_abc_leather"
    assert res_9b_short["attributes"]["material"]["value"] == "ABC皮革"

    # 5. Structured shorter sibling ("星纹柔革") + enclosing longer synonym in title -> upgraded to "ABC皮革"
    res_struct_sib = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d3_struct_sibling",
                "sourceDataset": "lxa_market_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "material_name": "星纹柔革",
                    "title": "SOLENNE VARIS ABC 星纹柔革 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_struct_sib["attributes"]["material"]["conceptId"] == "mat_fx_abc_leather"

    # 5b. Empty structured material -> fallback lexicon_scan picks longer spaced child synonym with verbatim span
    res_fb_spaced = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d3_fallback_scan_spaced",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "箱包",
                    "brand_name": "SOLENNE VARIS/索伦",
                    "title": "SOLENNE VARIS ABC 星纹柔革 单肩包 XS0012",
                },
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_fb_spaced["attributes"]["material"]["conceptId"] == "mat_fx_abc_leather"
    assert res_fb_spaced["attributes"]["material"]["value"] == "ABC皮革"
    assert res_fb_spaced["attributes"]["material"]["span"] == "ABC 星纹柔革"

    # 6. Negative cases: without enclosing "ABC" prefix, shorter concept ("星纹柔革") still wins
    for rid, title in (
        ("d3_neg_plain", "SOLENNE VARIS 星纹柔革 单肩包 XS0012"),
        ("d3_neg_after", "SOLENNE VARIS 星纹柔革 ABC 单肩包 XS0012"),
        ("d3_neg_other_prefix", "SOLENNE VARIS XYZ 星纹柔革 单肩包 XS0012"),
    ):
        res_neg = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={
                    "recordId": rid,
                    "sourceDataset": "lxa_market_products",
                    "item": {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "皮革", "title": title},
                    "images": [],
                },
                model_client=empty_client,
                allow_visual_routing=False,
            )
        )
        assert res_neg["attributes"]["material"]["conceptId"] == "mat_fx_grained_leather", f"{rid}: got {res_neg['attributes']['material']}"


def test_v4_defect4_unique_child_tail_prevents_hypernym_collapse(tmp_path: Path) -> None:
    """Defect 4: Unique prefix-stripped child tail resolves to child; exact parent surface stays parent."""
    fx_lex_dir = _build_general_rules_fixture_lexicon(tmp_path)
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    bundle["globalConfig"]["publicLexiconPath"] = str(fx_lex_dir)
    compiled = compile_v4_bundle(bundle)
    lex = compiled.lexicon
    assert lex is not None
    bag_mat_pol = compiled.branches_by_category["箱包"].effective_attrs_by_code["material"]["parseConfig"]["lexiconResolvePolicy"]
    empty_client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Positive: unique tail after brand prefix -> child concept ("奥瑞拉珠光涂层织布")
    h_tail = lex.resolve_phrase("material", "珠光涂层织布", category="箱包", policy=bag_mat_pol)
    assert h_tail.matched and h_tail.concept_id == "mat_fx_orelia_cloth"

    # 2. Positive: unique tail after non-brand pattern prefix ("星云微光织布" -> "微光织布")
    h_pat_tail = lex.resolve_phrase("material", "微光织布", category="箱包", policy=bag_mat_pol)
    assert h_pat_tail.matched and h_pat_tail.concept_id == "mat_fx_nebula_cloth"

    # 3. Positive end-to-end: structured tail, composite first-item tail, glued title tail, parent->tail refinement, and 9B hypernym collapse rescue
    for rid, item, client, exp_cid in (
        (
            "d4_struct_tail",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "珠光涂层织布", "title": "SOLENNE VARIS 单肩包 XS0012"},
            empty_client,
            "mat_fx_orelia_cloth",
        ),
        (
            "d4_comp_first_tail",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "珠光涂层织布, 小牛皮", "title": "SOLENNE VARIS 单肩包 XS0012"},
            empty_client,
            "mat_fx_orelia_cloth",
        ),
        (
            "d4_title_brand_tail_glued",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 黑色珠光涂层织布单肩包 XS0012"},
            empty_client,
            "mat_fx_orelia_cloth",
        ),
        (
            "d4_title_pattern_tail",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 黑色 微光织布 单肩包 XS0012"},
            empty_client,
            "mat_fx_nebula_cloth",
        ),
        (
            "d4_struct_parent_refined_by_tail",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "织布", "title": "SOLENNE VARIS 黑色 珠光涂层织布 单肩包 XS0012"},
            empty_client,
            "mat_fx_orelia_cloth",
        ),
        (
            "d4_9b_hypernym_rescued",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 黑色 珠光涂层织布 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"material": {"source_field": "title", "span": "珠光涂层织布", "value": "织布"}}),
            ),
            "mat_fx_orelia_cloth",
        ),
    ):
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "lxa_market_products", "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["material"]["status"] == "ok", f"{rid}: got {res['attributes']['material']}"
        assert res["attributes"]["material"]["conceptId"] == exp_cid, f"{rid}: expected {exp_cid}, got {res['attributes']['material']}"

    # 4. REQUIRED NEGATIVE: exact parent surface ("织布") MUST still resolve to parent ("mat_fx_woven_cloth")!
    h_parent = lex.resolve_phrase("material", "织布", category="箱包", policy=bag_mat_pol)
    assert h_parent.matched and h_parent.concept_id == "mat_fx_woven_cloth"
    res_exact_parent_struct = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d4_neg_exact_parent_struct",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "织布", "title": "SOLENNE VARIS 黑色 织布 单肩包 XS0012"},
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_exact_parent_struct["attributes"]["material"]["conceptId"] == "mat_fx_woven_cloth"
    assert res_exact_parent_struct["attributes"]["material"]["value"] == "织布"

    res_exact_parent_title = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d4_neg_exact_parent_title",
                "sourceDataset": "std_sku_products",
                "item": {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 黑色 织布 单肩包 XS0012"},
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_exact_parent_title["attributes"]["material"]["conceptId"] == "mat_fx_woven_cloth"
    assert res_exact_parent_title["attributes"]["material"]["value"] == "织布"

    # 5. Negative: ambiguous tail shared by 2 distinct children must NOT pick either child
    h_ambig = lex.resolve_phrase("material", "斜纹涂层织布", category="箱包", policy=bag_mat_pol)
    assert h_ambig.concept_id == "mat_fx_woven_cloth"

    # 6. Negative: unrelated modifier + parent falls back to parent
    h_unrel = lex.resolve_phrase("material", "重磅加厚织布", category="箱包", policy=bag_mat_pol)
    assert h_unrel.concept_id == "mat_fx_woven_cloth"


def test_v4_defect5_appearance_descriptions_excluded_from_material() -> None:
    """Defect 5: Appearance descriptions (……效果/……感/……质感) must not extract material; faux-X lexicon terms stay intact."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    empty_client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # Positive cases: appearance phrases must produce MISSING across categories & both CPU/9B paths
    apparel_empty_client = ModelClient(
        settings=_make_v4_settings(),
        transport=_make_override_9b_transport({}, route_category="服装"),
    )
    pos_cases = [
        # Apparel title with 仿麂皮效果连帽衫 (empty 9B)
        ("d5_apparel_effect_cpu", {"category_name": "服装", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿麂皮效果连帽衫 XS0012"}, apparel_empty_client),
        # Apparel title with 9B outputting span="仿麂皮效果", value="麂皮"
        (
            "d5_apparel_effect_9b_span",
            {"category_name": "服装", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿麂皮效果连帽衫 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"material": {"source_field": "title", "span": "仿麂皮效果", "value": "麂皮"}}, route_category="服装"),
            ),
        ),
        # Apparel title with 9B outputting only inner span="麂皮", value="麂皮"
        (
            "d5_apparel_effect_9b_inner",
            {"category_name": "服装", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿麂皮效果连帽衫 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"material": {"source_field": "title", "span": "麂皮", "value": "麂皮"}}, route_category="服装"),
            ),
        ),
        # Apparel title with 9B outputting broader span="仿麂皮效果连帽衫", value="麂皮"
        (
            "d5_apparel_effect_9b_broad",
            {"category_name": "服装", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿麂皮效果连帽衫 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"material": {"source_field": "title", "span": "仿麂皮效果连帽衫", "value": "麂皮"}}, route_category="服装"),
            ),
        ),
        # Bag titles with ……感 / ……质感 / 仿鳄纹效果
        ("d5_bag_feel", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 皮革感 单肩包 XS0012"}, empty_client),
        ("d5_bag_texture", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿鳄鱼皮质感 托特包 XS0012"}, empty_client),
        ("d5_bag_faux_effect", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿鳄纹效果 单肩包 XS0012"}, empty_client),
        # Structured appearance description & composite with appearance first
        ("d5_struct_effect", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "仿麂皮效果", "title": "SOLENNE VARIS 单肩包 XS0012"}, empty_client),
        ("d5_comp_effect_first", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "仿麂皮效果, 小牛皮", "title": "SOLENNE VARIS 单肩包 XS0012"}, empty_client),
    ]
    for rid, item, client in pos_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "lxa_market_products", "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["material"]["status"] == "missing", f"{rid}: expected MISSING, got {res['attributes']['material']}"

    # Coarse structured material ("皮革") must NOT be refined by an appearance description ("仿鳄鱼皮效果") in title
    res_no_refine = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "d5_no_refine_from_effect",
                "sourceDataset": "lxa_market_products",
                "item": {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "皮革", "title": "SOLENNE VARIS 仿鳄鱼皮效果 单肩包 XS0012"},
                "images": [],
            },
            model_client=empty_client,
            allow_visual_routing=False,
        )
    )
    assert res_no_refine["attributes"]["material"]["status"] == "ok"
    assert res_no_refine["attributes"]["material"]["value"] == "皮革"

    # Negative cases: ordinary lexicon faux-X synthetic materials & real materials remain unaffected
    neg_cases = [
        ("d5_neg_faux_leather", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿皮 单肩包 XS0012"}, empty_client, "人造革"),
        (
            "d5_neg_faux_leather_9b",
            {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 仿皮 单肩包 XS0012"},
            ModelClient(
                settings=_make_v4_settings(),
                transport=_make_override_9b_transport({"material": {"source_field": "title", "span": "仿皮", "value": "仿皮"}}),
            ),
            "人造革",
        ),
        ("d5_neg_faux_shearling", {"category_name": "服装", "brand_name": "SOLENNE VARIS/索伦", "material_name": "仿羊毛革", "title": "SOLENNE VARIS 仿羊毛革 外套 XS0012"}, empty_client, "人造羊毛革"),
        ("d5_neg_faux_crystal", {"category_name": "首饰", "brand_name": "SOLENNE VARIS/索伦", "material_name": "仿水晶", "title": "SOLENNE VARIS 仿水晶 耳环 XS0012"}, empty_client, "水钻"),
        ("d5_neg_prefix_texture", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 质感小牛皮 单肩包 XS0012"}, empty_client, "小牛皮"),
        ("d5_neg_real_plus_effect", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "title": "SOLENNE VARIS 小牛皮 鳄鱼皮效果 单肩包 XS0012"}, empty_client, "小牛皮"),
        ("d5_neg_comp_real_first", {"category_name": "箱包", "brand_name": "SOLENNE VARIS/索伦", "material_name": "小牛皮, 仿麂皮效果", "title": "SOLENNE VARIS 单肩包 XS0012"}, empty_client, "小牛皮"),
    ]
    for rid, item, client, exp_mat in neg_cases:
        res = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "lxa_market_products", "item": item, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert res["attributes"]["material"]["status"] == "ok", f"{rid}: expected {exp_mat}, got {res['attributes']['material']}"
        assert res["attributes"]["material"]["value"] == exp_mat, f"{rid}: expected {exp_mat}, got {res['attributes']['material']}"
