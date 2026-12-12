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
        "v4_parsers.py",
        "v4_router.py",
        "v4_extractor.py",
        "v4_export.py",
        "v4_engine.py",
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
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "CELINE METAL FRAME 25金属和皮革太阳眼镜 4S250CMBL"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "HERMES 羊绒围巾 黑色"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "LV 老花皮带 腰带 M9043"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "PRADA 渔夫帽 黑色"}, "配饰"),
        ("lxa_market_products", {"category_name": "配饰", "title": "Montblanc 钢笔 大班 119688"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "HERMES Rodeo 小马包挂件"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "LV 皮革钥匙扣 M65221"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "DIOR 刺绣宽肩带 包肩带"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "title": "MIU MIU 编织手机挂绳"}, "配饰"),
        # Socks & sleeveless cape -> 服装
        ("lxa_market_products", {"category_name": "服装", "title": "GUCCI 提花棉质袜子 男款 黑色"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "WOLFORD 黑色连裤袜 女款"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "BURBERRY 羊绒无袖斗篷 女款 卡其色"}, "服装"),
        # Pocket watch -> 腕表
        ("std_sku_products", {"category_name": "腕表", "title": "Patek Philippe 18K黄金怀表 973J"}, "腕表"),
        # Complete watch whose title ends with 橡胶表带, backed by watch specs -> 腕表 (CPU 0 calls)
        ("xbiao_watch_products", {"title": "百年灵复仇者A1338012(橡胶表带)", "movement_type": "自动机械", "case_diameter_raw": "43毫米", "case_material": "精钢"}, "腕表"),
        # Suitcase -> 箱包
        ("ahs_unmapped_sku_products", {"category_name": "拉杆箱", "parent_category_name": "箱包", "title": "Rimowa 银色 铝镁合金 拉杆箱 30寸"}, "箱包"),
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
        ("std_sku_products", {"category_name": "首饰", "parent_category_name": "饰品", "brand_name": "Miu Miu", "model": "5IB066", "title": "Miu Miu 5IB066"}, True),
        # Standalone watch strap -> MUST escalate
        ("ahs_unmapped_sku_products", {"title": "原装适配劳力士潜航者型20mm橡胶替换表带 含折叠表扣"}, True),
        # Watch box / winder -> MUST escalate
        ("lxa_market_products", {"category_name": "箱包", "title": "LV COFFRET 8 MONTRES 腕表箱 小牛皮"}, True),
        ("ahs_unmapped_sku_products", {"title": "瑞士静音双表位自动机械表摇表器 上链盒 腕表收纳盒"}, True),
        # Non-target clock / teacup / speaker -> MUST escalate
        ("std_sku_products", {"category_name": "腕表", "title": "积家 Atmos 空气钟 座钟"}, True),
        # Series mentions watch while sale object is wallet -> MUST escalate (text-only enough)
        ("std_sku_products", {"category_name": "箱包", "title": "Cartier PANTHÈRE猎豹高级珠宝腕表系列 L3002165 钱包"}, False),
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
                "evidence": "积家空气钟座钟",
                "relation": "out_of_scope",
                "category": "非主品类",
                "textImageConflict": False,
                "confidence": "high",
            }
        )

    transport = MockModelTransport(fault_injector=_injector)
    client = ModelClient(settings=_make_v4_settings(), transport=transport)
    rec = {
        "recordId": "nt_1",
        "sourceDataset": "std_sku_products",
        "item": {"category_name": "腕表", "title": "积家 Atmos 空气钟 座钟 Q5101201"},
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
            "model": "T127.407.11.041.00",
            "title": "Tissot/天梭 力洛克 316L精钢 自动机械 腕表",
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
    assert parse_decimal_measure("41.00 毫米 x 47.40 毫米", diam_cfg)["value"] == "41×47.4mm"
    assert parse_decimal_measure("34.00x39.20mm", diam_cfg)["value"] == "34×39.2mm"
    assert parse_decimal_measure("长39.6mm 宽34mm", diam_cfg)["value"] == "34×39.6mm"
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
    assert parse_decimal_measure("长26 x 高15 x 宽7.5 cm", dim_cfg)["value"] == "26×7.5×15cm"
    assert parse_decimal_measure("29.0 x 26.5 x 9.5 厘米", dim_cfg)["value"] == "29×26.5×9.5cm"
    assert parse_decimal_measure("30寸", dim_cfg)["value"] == "30寸"
    # Unitless free text MUST be rejected!
    assert parse_decimal_measure("30*23", dim_cfg)["status"] == "missing"

    # Structured lxa L/W/H contract
    lxa_contract = compiled.bindings_by_dataset["lxa_market_products"]["fieldContracts"]["compositeAxisContracts"]["dimensions_cm"]
    assert parse_composite_axis_columns({"size_length": "26.00", "size_width": "12.00", "size_height": "20.00"}, lxa_contract, dim_cfg)["value"] == "26×12×20cm"
    assert parse_composite_axis_columns({"size_length": "0.00", "size_width": "0.00", "size_height": "0.00"}, lxa_contract, dim_cfg) is None

    # Season / season_year / ring_or_size
    sy_cfg = bag_br.effective_attrs_by_code["season_year"]["parseConfig"]
    assert parse_pattern_value("2023年", sy_cfg)["value"] == "2023年"
    assert parse_pattern_value("SS24", sy_cfg)["value"] == "SS24"
    assert parse_pattern_value("25C", sy_cfg)["status"] == "missing"

    sea_cfg = app_br.effective_attrs_by_code["season"]["parseConfig"]
    assert parse_pattern_value("fw22", sea_cfg)["value"] == "FW22"
    assert parse_pattern_value("冬季", sea_cfg)["value"] == "冬季"

    ring_cfg = jwl_br.effective_attrs_by_code["ring_or_size"]["parseConfig"]
    assert parse_pattern_value("58", ring_cfg)["value"] == "58"
    assert parse_pattern_value("均码", ring_cfg)["value"] == "均码"
    assert parse_pattern_value("f", ring_cfg)["value"] == "F"
    assert parse_pattern_value("925", ring_cfg)["status"] == "missing"

    # Labeled width + depth + height preserves all 3 axes in canonical order
    assert parse_decimal_measure("高度：10厘米 x 宽度：23.5厘米 x 深度：10厘米", dim_cfg)["value"] == "23.5×10×10cm"
    assert parse_decimal_measure("宽 5 英寸 x 高 8.5 英寸 x 深 6 英寸", dim_cfg)["value"] == "5×6×8.5英寸"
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
    assert parse_identifier_value("6000 K SC DT COL DRM R D CD", mc_cfg, from_structured=True)["value"] == "6000 K SC DT COL DRM R D CD"
    assert parse_identifier_value("434682 J9829 8133", mc_cfg, from_structured=True)["value"] == "434682 J9829 8133"
    assert parse_identifier_value("Sac a depeches 21", mc_cfg, from_structured=False)["status"] == "missing"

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
            "model": "5IB066-2B8G-F0002",
            "title": "Miu Miu/缪缪 5IB066-2B8G-F0002",
            "sku_name": "5IB066-2B8G-F0002",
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
    assert res["attributes"]["model_code"]["value"] == "5IB066-2B8G-F0002"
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
            "item": {"category_name": "首饰", "parent_category_name": "饰品", "title": "Miu Miu 5IB066"},
            "images": [],
        }
    else:
        # Unambiguous CPU-routed bag with unconsumed descriptive text guaranteed to hit 9B text extraction
        rec = {
            "recordId": f"flt_{stage}_{fault_kind}",
            "sourceDataset": "ahs_unmapped_sku_products",
            "item": {
                "category_name": "箱包",
                "brand_name": "PRADA/普拉达",
                "title": "PRADA/普拉达 黑色 尼龙 单肩包 2ZT007",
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
                "title": "雪铁纳都市元素C030.250.16.056.00",
                "brand_name": "雪铁纳",
                "series_name": "都市元素",
                "model": "C030.250.16.056.00",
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
                "brand_name": "VALEXTRA/万莱斯特",
                "series_name": "Iside",
                "material_name": "牛皮",
                "size_class_name": "中号",
                "size_length": "26.00",
                "size_width": "12.00",
                "size_height": "20.00",
                "title": "VALEXTRA/万莱斯特 手提包 Iside 粒面牛皮 中号 马拉斯卡红 WBES0056",
            },
        },
        {
            "id": "r3",
            "datasetName": "std_sku_products",
            "payload": {
                "category_name": "首饰",
                "parent_category_name": "饰品",
                "brand_name": "Miu Miu/缪缪",
                "model": "5IB066-2B8G-F0002",
                "title": "Miu Miu/缪缪 5IB066-2B8G-F0002",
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
