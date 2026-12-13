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
        # Ambiguous non-target (e.g. lifestyle/gift or watch-box edge) escalates to 4B,
        # while explicit clocks/cups/speakers resolve directly on CPU to 非主品类.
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
    # 1. Explicit non-target clock resolves directly on CPU -> 非主品类 with 0 4B and 0 9B calls
    rec_clock = {
        "recordId": "nt_clock",
        "sourceDataset": "std_sku_products",
        "item": {"category_name": "腕表", "title": "积家 Atmos 空气钟 座钟 Q5101201"},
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
        "item": {"title": "瑞士静音双表位自动机械表摇表器 上链盒 腕表收纳盒"},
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
    assert parse_decimal_measure("长26 x 高15 x 宽7.5 cm", dim_cfg)["value"] == "26×15×7.5cm"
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


# ------------------------------------------------------------------------------
# 7. Conventions & Rework Generalized Failure-Class Regression Tests
# ------------------------------------------------------------------------------


def test_v4_rework_routing_four_rules_and_positive_protection() -> None:
    """Verify all 4 A1 routing rules (scarf/shawl, bag strap/charm, clocks, cups/speakers) and modifier protection."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    cases = [
        # Rule 1: shawls/scarves misfiled under 服装 -> 配饰; garment modifiers stay 服装
        ("lxa_market_products", {"category_name": "服装", "title": "Burberry 休闲格纹 羊绒 披肩 女款 黑色 8029387"}, "配饰"),
        ("lxa_market_products", {"category_name": "服装", "title": "Burberry FW22 围巾细节蒙太奇印花长袖披肩 女款 蓝色 80560931"}, "配饰"),
        ("lxa_market_products", {"category_name": "服装", "title": "Balenciaga FW22 纯色围巾领连帽夹克外套 女款 黑色 725348"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "LOUIS VUITTON FW22 披肩式套头卫衣 女款 米色 1A9NTY"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "LOUIS VUITTON SS23 纯色休闲带丝巾单排扣长袖衬衫 女款 白色 1AB918"}, "服装"),
        ("lxa_market_products", {"category_name": "服装", "title": "Givenchy FW21 衬里束腰中长款披肩领大衣 女款 深灰色 BWC09213"}, "服装"),
        # Rule 2: bag straps, phone lanyards, keychains -> 配饰; bags with detachable straps stay 箱包
        ("ahs_unmapped_sku_products", {"category_name": "箱包", "title": "LOEWE Anagram 浮雕通勤 包肩带 牛皮 99*4 棕褐色"}, "配饰"),
        ("std_sku_products", {"category_name": "首饰", "title": "Balenciaga/巴黎世家 EXPLORER挂绳 6745072101M1090"}, "配饰"),
        ("ahs_unmapped_sku_products", {"category_name": "箱包", "title": "DIOR Lingot 可调节可拆卸肩带 帆布拼牛皮革细节 公文包单肩斜挎手提包 灰色"}, "箱包"),
        ("lxa_market_products", {"category_name": "首饰", "title": "Harry Winston/海瑞温斯顿 首饰挂件 Charms 铂金 钻石 CMDPRD000HWL"}, "首饰/饰品"),
        # Rule 3: Atmos/table clocks -> 非主品类 even when filed under 腕表 with watch properties
        ("std_sku_products", {"category_name": "腕表", "title": "Jaeger/积家 ATMOS 空气钟系列 Q5755201", "properties_text": "表壳材质:黄铜；机芯类型:机械"}, "非主品类"),
        ("xbiao_watch_products", {"title": "百达翡丽圆顶座钟20216M-001", "brand_name": "百达翡丽", "case_material": "黄金"}, "非主品类"),
        # Rule 4: teacups / speakers filed under 配饰 -> 非主品类
        ("lxa_market_products", {"category_name": "配饰", "title": "Hermès/爱马仕 茶杯 茶杯 陶瓷 拼色 P055231P"}, "非主品类"),
        ("lxa_market_products", {"category_name": "配饰", "title": "LOUIS VUITTON/路易威登 音响 NANOGRAM 音箱 树脂 灰色 QAE000"}, "非主品类"),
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
    assert apply_text_cleaners("25C", ser_cfg, unknown_sentinels=unks)["status"] == "missing"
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
    assert parse_identifier_value("G36H0318 F", mc_cfg, from_structured=False)["value"] == "G36H0318"
    assert parse_identifier_value("Birkin 25", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("25Bag 25B", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("30 Montaigne", mc_cfg, from_structured=False)["status"] == "missing"
    assert parse_identifier_value("CF 25", mc_cfg, from_structured=False)["status"] == "missing"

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
                    "model_code": {"source_field": "title", "span": "80457741", "value": "80457741"},
                    "color": {"source_field": "title", "span": "卡其色", "value": "米色"},
                    "material": {"source_field": "material_name", "span": "丝", "value": "桑蚕丝"},
                    "apparel_style": {"source_field": "title", "span": "风衣", "value": "外套"},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                    "season": {"source_field": "title", "span": "SS22", "value": "SS22"},
                }
            )
        if "连裤袜" in user_txt:
            return _json_completion_response(
                {
                    "series": {"source_field": "", "span": "", "value": None},
                    "model_code": {"source_field": "title", "span": "FXZ528", "value": "FXZ528"},
                    "color": {"source_field": "title", "span": "肉色", "value": "米色"},
                    "material": {"source_field": "title", "span": "连裤袜", "value": "连裤袜"},
                    "apparel_style": {"source_field": "title", "span": "连裤袜", "value": "连体裤"},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                    "season": {"source_field": "title", "span": "SS22", "value": "SS22"},
                }
            )
        if "H202179Z J8" in user_txt:
            return _json_completion_response(
                {
                    "series": {"source_field": "", "span": "", "value": None},
                    "model_code": {"source_field": "title", "span": "H202179Z", "value": "H202179Z"},
                    "color": {"source_field": "title", "span": "黑棕", "value": "棕色"},
                    "material": {"source_field": "", "span": "", "value": None},
                    "shoe_style": {"source_field": "", "span": "", "value": None},
                    "sex": {"source_field": "title", "span": "女款", "value": "女款"},
                }
            )
        # Bag with unitless "30*23" where 9B tries to hallucinate "cm", plus Totem name guard
        return _json_completion_response(
            {
                "series": {"source_field": "", "span": "", "value": None},
                "model_code": {"source_field": "title", "span": "505342CWGEX", "value": "505342CWGEX"},
                "color": {"source_field": "title", "span": "黑色", "value": "黑色"},
                "material": {"source_field": "title", "span": "牛皮", "value": "牛皮"},
                "bag_style": {"source_field": "", "span": "", "value": None},
                "size_class": {"source_field": "title", "span": "25", "value": "25"},
                "dimensions_cm": {"source_field": "title", "span": "30*23", "value": "30×23cm"},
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
                "item": {"category_name": "服装", "brand_name": "Burberry", "material_name": "丝", "title": "Burberry SS22 长款纯色风衣 女款 卡其色 80457741"},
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
                "item": {"category_name": "服装", "brand_name": "FENDI", "title": "FENDI SS22 满印花连裤袜 女款 肉色 FXZ528"},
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
                "item": {"category_name": "鞋靴", "brand_name": "HERMES", "series_name": "高跟鞋", "title": "HERMES 高跟凉鞋 女款 黑棕 H202179Z J8"},
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_shoe["attributes"]["model_code"]["value"] == "H202179Z J8"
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
                "item": {"category_name": "箱包", "brand_name": "GUCCI", "title": "GUCCI Totem 25 30*23 黑色 牛皮 手提包 505342CWGEX"},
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
    h_case_pvd = compiled.lexicon.resolve_phrase("case_material", "精钢镀金，黄色PVD涂层", category="腕表", policy=case_pol)
    assert h_case_pvd.matched and h_case_pvd.canonical_label == "精钢镀金"
    h_crys = compiled.lexicon.resolve_phrase("crystal_material", "防反光凸透式蓝宝石水晶玻璃，小窗凸透镜放大日历", category="腕表", policy=crys_pol)
    assert h_crys.matched and h_crys.canonical_label == "防眩蓝宝石水晶玻璃"
    h_bkl = compiled.lexicon.resolve_phrase("buckle_type", "折叠扣，蚝式摺扣配5毫米易调链节伸展系统", category="腕表", policy=bkl_pol)
    assert h_bkl.matched and h_bkl.canonical_label == "蚝式折扣"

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
                    "model_code": {"source_field": "model", "span": "4500V/110A-B128", "value": "4500V/110A-B128"},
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
                    "model": "4500V/110A-B128",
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
        ("腕表", "积家 Atmos 空气钟 镀金座钟", "非主品类"),
        ("腕表", "劳力士 原装空表盒 绿盒", "非主品类"),
        ("首饰", "卡地亚 独立出售 空首饰盒 戒指盒", "非主品类"),
        ("箱包", "香奈儿 原装防尘袋 棉布保护袋", "非主品类"),
        ("箱包", "路易威登 老花 眼镜盒 墨镜盒", "非主品类"),
        ("箱包", "爱马仕 小牛皮 眼镜包", "非主品类"),
        ("箱包", "万宝龙 小牛皮 笔袋 文具袋", "非主品类"),
        ("箱包", "爱马仕 记事本封套 笔记本套", "非主品类"),
        ("箱包", "路易威登 旅行香水盒 100ml", "非主品类"),
        ("其他", "瓷器 茶杯 茶具套装", "非主品类"),
        # 配饰 overriding 首饰/箱包/服装
        ("首饰", "爱马仕 Regate 丝巾扣 围巾环 金色", "配饰"),
        ("服装", "爱马仕 90cm 真丝丝巾 方巾", "配饰"),
        ("服装", "路易威登 羊绒围巾 披肩", "配饰"),
        ("首饰", "迪奥 太阳镜 墨镜 黑色", "配饰"),
        ("箱包", "爱马仕 H扣 真皮腰带 皮带", "配饰"),
        ("服装", "普拉达 尼龙 渔夫帽 帽子", "配饰"),
        ("服装", "爱马仕 真丝领带 男款", "配饰"),
        ("服装", "香奈儿 羊绒手套 女款", "配饰"),
        ("首饰", "万宝龙 大班 钢笔 墨水笔", "配饰"),
        ("箱包", "爱马仕 Rodeo 小马 包挂件", "配饰"),
        ("首饰", "路易威登 金属 钥匙扣 钥匙圈", "配饰"),
        ("箱包", "迪奥 Oblique 刺绣 包肩带 宽肩带", "配饰"),
        ("箱包", "普拉达 尼龙 手机挂绳", "配饰"),
        # 腕表: pocket watch + whole watch ending in 帆布表带
        ("首饰", "百达翡丽 18K黄金 猎壳怀表 手动机械", "腕表"),
        ("腕表", "宝珀 五十噚深潜器 5000-1110-B52A 精钢陨石灰盘帆布表带", "腕表"),
        # 服装: socks, tights, camisole, apparel suit
        ("配饰", "古驰 GG提花 中筒袜 袜子", "服装"),
        ("配饰", "芬迪 满印花 连裤袜 女款", "服装"),
        ("配饰", "普拉达 针织 吊带背心 女款", "服装"),
        ("配饰", "古驰 双G提花 运动服套装 男款", "服装"),
        # 箱包: suitcase & hard trunk
        ("配饰", "日默瓦 Classic 银色 铝镁合金 拉杆箱 28寸", "箱包"),
        ("配饰", "高雅德 硬质收纳箱 旅行箱", "箱包"),
        # 首饰/饰品: brooch filed under apparel
        ("服装", "香奈儿 双C水钻 西装胸针 金色", "首饰/饰品"),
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
    assert parse_decimal_measure("30*23", dim_cfg)["status"] == "missing"
    assert parse_decimal_measure("底长20", dim_cfg)["status"] == "missing"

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
        if "卡通拼色" in txt:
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
            record={"recordId": "c6_app_trail", "sourceDataset": "lxa_market_products", "item": {"category_name": "服装", "brand_name": "GUCCI", "title": "GUCCI 卡通拼色提花羊绒衫 女 蓝色"}, "images": []},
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
            record={"recordId": "c6_bag_woc", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "CHANEL", "title": "CHANEL 银色/银白色 WOC 链条发财包"}, "images": []},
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
                    "model": "M126610LN-0001",
                    "sex": "男士",
                    "movement_type": "自动机械",
                    "movement_model": "Cal.3235",
                    "case_diameter_raw": "41mm",
                    "case_material": "蚝式钢",
                    "bezel_material": "Cerachrom陶质字圈",
                    "crystal_material": "抗刮损蓝水晶，小窗凸透镜放大日历",
                    "dial_color": "黑色",
                    "dial_shape": "圆形",
                    "bracelet_material": "蚝式钢",
                    "buckle_type": "蚝式摺扣配5毫米易调链节伸展系统",
                    "water_resistance": "300米",
                    "power_reserve": "70小时",
                    "functions": "日期显示",
                    "title": "劳力士 潜航者型 M126610LN-0001 自动机械 男表",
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
                    "model_code": _slot("model_code", "M126610LN-0001", "腕表"),
                    "sex": _slot("sex", "男", "腕表"),
                    "movement_type": _slot("movement_type", "自动机械", "腕表"),
                    "movement_model": _slot("movement_model", "3235", "腕表"),
                    "case_diameter_mm": _slot("case_diameter_mm", "41mm", "腕表"),
                    "case_material": _slot("case_material", "蚝式钢", "腕表"),
                    "bezel_material": _slot("bezel_material", "陶瓷", "腕表"),
                    "crystal_material": _slot("crystal_material", "抗刮损蓝宝石水晶玻璃", "腕表"),
                    "dial_color": _slot("dial_color", "黑色", "腕表"),
                    "dial_shape": _slot("dial_shape", "圆形", "腕表"),
                    "strap_material": _slot("strap_material", "蚝式钢", "腕表"),
                    "buckle_type": _slot("buckle_type", "蚝式折扣", "腕表"),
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


def test_v4_m1_rework_cause1_model_code_variants() -> None:
    """Cause 1: model_code glued after color/CJK, end-of-title, space-segmented, trailing isolated F, rejections."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Glued after color word in title (9B misses -> fallbackScan recovers)
    r1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_glued_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "LOUIS VUITTON/路易威登", "title": "路易威登 老花 棕色M45678 单肩包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r1["attributes"]["model_code"]["value"] == "M45678"

    # 2. Space-segmented model code at end of title
    r2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_space_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "GUCCI/古驰", "title": "古驰 黑色 小牛皮 手提包 505342 CWGEX"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r2["attributes"]["model_code"]["value"] == "505342 CWGEX"

    # 3. Glued after color word + trailing isolated ' F' stripped (only isolated F!)
    r3 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_f", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "NIKE/耐克", "title": "耐克 运动鞋 白色DZ5485-612 F"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r3["attributes"]["model_code"]["value"] == "DZ5485-612"

    # 4. Attached 'F' without space is preserved (not stripped)
    r4 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_attached_f", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "NIKE/耐克", "title": "耐克 运动鞋 白色DZ5485-612F"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r4["attributes"]["model_code"]["value"] == "DZ5485-612F"

    # 5. Two-segment code at end of shoe title (left+right extension)
    r5 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_shoe_2seg", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "GUCCI/古驰", "title": "古驰 小牛皮 板鞋 654321 AAA01"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r5["attributes"]["model_code"]["value"] == "654321 AAA01"

    # 6. Rejections: dimensions, all-zero, shoe size EU42, pure CJK
    r6 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_rej_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "CELINE/赛琳", "title": "赛琳 黑色 小牛皮 单肩包 25x14x9cm 00000"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r6["attributes"]["model_code"]["status"] == "missing"

    r7 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_rej_size", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "鞋靴", "brand_name": "NIKE/耐克", "title": "耐克 黑色 运动鞋 EU42"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r7["attributes"]["model_code"]["status"] == "missing"


def test_v4_m1_rework_cause2_hard_negative_routing() -> None:
    """Cause 2 (R1.2): watch-source oversized/clock -> 非主品类; hooked small leather goods -> 箱包; real charm -> 配饰."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. Watch source with oversized structured diameter (135mm) and no "座钟" text -> 非主品类
    r_diam = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_diam", "sourceDataset": "xbiao_watch_products", "item": {"brand_name": "百达翡丽", "series_name": "圆顶系列", "case_diameter_raw": "135mm", "movement_type": "机械", "title": "百达翡丽 圆顶系列 机械 135mm"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_diam["category"] == "非主品类"
    assert r_diam["trace"]["route"]["method"] == "cpu"

    # 2. Watch source with clock / Atmos series name -> 非主品类
    for rid, sname in [("hn_clock", "Table Clock"), ("hn_atmos", "Atmos Classique")]:
        rc = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "xbiao_watch_products", "item": {"brand_name": "积家", "series_name": sname, "movement_type": "机械", "title": f"积家 {sname} 经典"}, "images": []},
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
            record={"recordId": "hn_phone", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "PRADA", "title": "普拉达 黑色 尼龙 带挂钩 手机袋", "size_length": "11", "size_width": "2.5", "size_height": "18"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_phone["category"] == "箱包"

    r_card = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_card", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "CELINE", "title": "赛琳 棕色 涂层帆布 配挂钩 卡片小袋", "size_length": "13", "size_width": "1", "size_height": "9"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_card["category"] == "箱包"

    # 4. Actual bag charm -> 配饰
    r_charm = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "hn_charm", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "HERMES", "title": "爱马仕 小羊皮 Rodeo 包挂件 棕色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_charm["category"] == "配饰"


def test_v4_m1_rework_cause3_jewelry_metal_material_and_series() -> None:
    """Cause 3 + 首饰.series: purity word orders, R4.2 first-listed composite, color-concat isolation, series FP guard."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    client = ModelClient(settings=_make_v4_settings(), transport=_make_empty_9b_transport())

    # 1. 黄金750 -> 18K黄金 + 贵金属 (even with coarse structured 材质=750)
    r_750y = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_750y", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "CARTIER", "series_name": "LOVE", "title": "卡地亚 LOVE 黄金750 手镯", "properties_map": {"材质": "750"}}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_750y["attributes"]["metal"]["value"] == "18K黄金"
    assert r_750y["attributes"]["material"]["value"] == "贵金属"

    # 2. 白18K金 / 750玫瑰金 preserve exact purity + tint (never collapse to hypernym)
    r_w18 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_w18", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "CARTIER", "title": "卡地亚 白18K金 钻石 戒指"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_w18["attributes"]["metal"]["value"] == "18K白金"
    assert r_w18["attributes"]["material"]["value"] == "贵金属"

    # 3. Non-precious composite R4.2 first-listed: 珐琅 镀钯金 -> 珐琅; 合金/镀银/镀金,皮 -> 合金
    r_enamel = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_enamel", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 珐琅 镀钯金 手镯"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_enamel["attributes"]["material"]["value"] == "珐琅"
    assert r_enamel["attributes"]["metal"]["status"] == "missing"

    r_alloy = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_alloy", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 合金/镀银/镀金,皮 项链"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_alloy["attributes"]["material"]["value"] == "合金"
    assert r_alloy["attributes"]["metal"]["status"] == "missing"

    # 4. Color concatenation 玫瑰金绿色 -> color=拼色, NO metal, NO material
    r_cc = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_cc", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金绿色 耳环", "properties_map": {"主颜色": "玫瑰金绿色"}, "properties_text": "主颜色: 玫瑰金绿色"}, "images": []},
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
            record={"recordId": "j_sfp1", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "PIAGET/伯爵", "title": "伯爵 18K玫瑰金 钻石 项链"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_sfp1["attributes"]["series"]["status"] == "missing"

    r_sfp2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "j_sfp2", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "CHANEL/香奈儿", "title": "香奈儿 金属 19号 戒指"}, "images": []},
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
        ("mc_c1", "箱包", "主颜色", "红色/白色", "古驰 单肩包"),
        ("mc_c2", "箱包", "颜色", "黑及金", "香奈儿 手提包"),
        ("mc_c3", "箱包", "颜色", "金色,黑色", "迪奥 斜挎包"),
        ("mc_c4", "鞋靴", "主颜色", "黑色/白色/红色", "耐克 运动鞋"),
    ]:
        r = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={"recordId": rid, "sourceDataset": "std_sku_products", "item": {"category_name": cat, "brand_name": "GUCCI", "title": title, "properties_map": {key: col_val}}, "images": []},
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert r["attributes"]["color"]["value"] == "拼色", f"{rid} expected 拼色, got {r['attributes']['color']}"

    # Apparel ruling preserved: description mentions 拼色, trailing color slot says 蓝色 -> 蓝色
    r_app = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mc_apparel", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "服装", "brand_name": "PRADA", "title": "普拉达 条纹拼色针织开衫 女 蓝色"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_app["attributes"]["color"]["value"] == "蓝色"

    # Cause 5a: EVA sole in structured field overridden by title upper material 小牛皮
    r_eva = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_eva", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "GUCCI", "material_name": "EVA", "title": "古驰 白色 小牛皮 运动鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_eva["attributes"]["material"]["value"] == "小牛皮"

    # Cause 5b: Same-entity finer subtype refinement (小牛皮 -> 粒面小牛皮 / 光滑小牛皮 / 蜡质小牛皮)
    r_fine_shoe = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_fine_shoe", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "HERMES", "material_name": "小牛皮", "title": "爱马仕 黑色 粒面小牛皮 乐福鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_fine_shoe["attributes"]["material"]["value"] == "粒面小牛皮"

    r_fine_bag = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_fine_bag", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "CELINE", "material_name": "小牛皮", "title": "赛琳 黑色 光滑小牛皮 单肩包"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_fine_bag["attributes"]["material"]["value"] == "光滑小牛皮"

    # Cause 5c: 绒面 -> 麂皮
    r_suede = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "mat_suede", "sourceDataset": "lxa_market_products", "item": {"category_name": "鞋靴", "brand_name": "TOD'S", "material_name": "绒面", "title": "托德斯 棕色 绒面 豆豆鞋"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_suede["attributes"]["material"]["value"] == "麂皮"


def test_v4_m1_rework_cause6_7_8_and_dial_color() -> None:
    """Cause 6 (functions R8.3), Cause 7 (movement_model R4.5), Cause 8 (luggage dimensions_cm), watch dial_color."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    def _hallucinating_datejust_9b(body: dict[str, Any], _n: int) -> httpx.Response:
        rf = body.get("response_format") or {}
        props = ((rf.get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        out: dict[str, Any] = {
            k: ({"source_field": "", "span": "", "values": []} if "values" in (v.get("properties") or {}) else {"source_field": "", "span": "", "value": None})
            for k, v in props.items()
        }
        user_msg = str((body.get("messages") or [{}])[-1].get("content") or "")
        if "日志型" in user_msg and "functions" in out:
            # Simulate 9B hallucinating 日期显示 from non-synonym series name 日志型
            out["functions"] = {"source_field": "title", "span": "日志型", "values": ["日期显示"]}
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

    client = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(fault_injector=_hallucinating_datejust_9b))

    # Cause 6 + dial_color fallback: 日志型 + 上市年份/发售日期 -> functions MUST be missing; 蓝盘 -> dial_color=蓝色
    r_dj = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "fn_dj",
                "sourceDataset": "std_sku_products",
                "item": {
                    "category_name": "腕表",
                    "brand_name": "ROLEX/劳力士",
                    "series_name": "日志型",
                    "title": "劳力士 日志型 精钢表壳 蓝盘 36mm 自动机械腕表",
                    "properties_map": {"上市年份": "2022", "发售日期": "2022-05"},
                    "properties_text": "上市年份: 2022; 发售日期: 2022-05",
                },
                "images": [],
            },
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_dj["attributes"]["functions"]["status"] == "missing"
    assert r_dj["attributes"]["dial_color"]["value"] == "蓝色"

    # Cause 6 explicit lexicon synonyms ARE extracted
    r_fn_ok = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={
                "recordId": "fn_ok",
                "sourceDataset": "xbiao_watch_products",
                "item": {
                    "brand_name": "欧米茄",
                    "series_name": "超霸",
                    "title": "欧米茄 超霸 计时码表 月相 42mm 腕表",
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

    # Cause 7: movement_model short 3-letter alpha code & ligne ''' notation
    for rid, mm_raw, exp_mm in [
        ("mm_eta", "ETA", "ETA"),
        ("mm_l1", "13''' 200", "13 200"),
        ("mm_l2", "11½'''", "11 1/2"),
    ]:
        rm = asyncio.run(
            run_single_v4(
                compiled=compiled,
                record={
                    "recordId": rid,
                    "sourceDataset": "xbiao_watch_products",
                    "item": {
                        "brand_name": "浪琴",
                        "movement_type": "自动机械",
                        "movement_model": mm_raw,
                        "case_diameter_raw": "40mm",
                        "title": "浪琴 精钢表壳 银色表盘 40mm 腕表",
                    },
                    "images": [],
                },
                model_client=client,
                allow_visual_routing=False,
            )
        )
        assert rm["attributes"]["movement_model"]["value"] == exp_mm
        assert rm["attributes"]["dial_color"]["value"] == "银色"

    # Cause 8: luggage single-axis dimensions_cm (17寸 / 28英寸) from structured size_name & title
    r_lug1 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "lug_17", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "brand_name": "RIMOWA", "size_name": "17寸", "title": "日默瓦 银色 铝镁合金 17寸 拉杆箱"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_lug1["attributes"]["dimensions_cm"]["value"] == "17寸"

    r_lug2 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record={"recordId": "lug_28", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "箱包", "brand_name": "RIMOWA", "title": "日默瓦 黑色 聚碳酸酯 28英寸 旅行箱"}, "images": []},
            model_client=client,
            allow_visual_routing=False,
        )
    )
    assert r_lug2["attributes"]["dimensions_cm"]["value"] == "28英寸"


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
            "payload": {"category_name": "奢侈品", "brand_name": "GUCCI", "title": "GUCCI 2024新款 经典款"},
            "images": ["http://img.offline.local/vis1.png"],
        },
        {
            "id": "a11_vis_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "奢侈品", "brand_name": "PRADA", "title": "PRADA 经典黑色"},
            "images": ["http://img.offline.local/vis2.png"],
        },
        # 6 CPU-routed records with unconsumed text -> trigger 9B extraction
        {
            "id": "a11_bag_1",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "箱包", "brand_name": "CHANEL", "title": "香奈儿 黑色 小羊皮 单肩包"},
            "images": [],
        },
        {
            "id": "a11_bag_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "箱包", "brand_name": "DIOR", "title": "迪奥 白色 小牛皮 手提包"},
            "images": [],
        },
        {
            "id": "a11_shoe_1",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "鞋靴", "brand_name": "NIKE", "title": "耐克 白色 运动鞋"},
            "images": [],
        },
        {
            "id": "a11_shoe_2",
            "datasetName": "lxa_market_products",
            "payload": {"category_name": "鞋靴", "brand_name": "GUCCI", "title": "古驰 黑色 小牛皮 乐福鞋"},
            "images": [],
        },
        {
            "id": "a11_jwl_1",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "首饰", "brand_name": "CARTIER", "title": "卡地亚 18K玫瑰金 手镯"},
            "images": [],
        },
        {
            "id": "a11_watch_1",
            "datasetName": "std_sku_products",
            "payload": {"category_name": "腕表", "brand_name": "ROLEX", "title": "劳力士 精钢 蓝盘 40mm 腕表"},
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
# M1 Round-3 Synthetic Regression Tests (3 Remaining Failing Cells)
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
                if any(tok in user_txt for tok in ("腕表", "瑞表", "表壳", "蓝盘", "表带"))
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


def test_v4_m1r3_gap1_watch_dial_color_standalone_and_part_isolation() -> None:
    """M1R3 Gap 1 (A3 腕表.dial_color): standalone unqualified watch colors count as dial_color; explicit non-dial parts excluded."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    empty_client = _make_r3_mock_client(default_route_category="腕表")

    positive_cases = [
        ("r3_w_blue", "lxa_market_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 瑞表 蓝色 210.30.42.20.03.001 蓝色"}, "蓝色"),
        ("r3_w_black", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 潜航者 瑞表 黑色 126610LN 黑色"}, "黑色"),
        ("r3_w_silver", "lxa_market_products", {"category_name": "腕表", "brand_name": "CARTIER/卡地亚", "title": "卡地亚 蓝气球 瑞表 银白色 W69012Z4 银白色"}, "银色"),
        ("r3_w_champagne", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 日志型 瑞表 香槟金 126233 香槟金"}, "金色"),
        ("r3_w_rosegold", "lxa_market_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 星座 瑞表 玫瑰金色 131.20.29.20.99.001"}, "玫瑰金色"),
        ("r3_w_mop", "lxa_market_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 星座 瑞表 白贝母 131.10.28.60.55.001"}, "白色"),
        ("r3_w_midnight", "lxa_market_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 瑞表 午夜蓝 210.30.42.20 午夜蓝"}, "蓝色"),
        ("r3_w_olive", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 日志型 瑞表 橄榄绿 126234 橄榄绿"}, "绿色"),
        ("r3_w_single", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 迪通拿 瑞表 黑 116500LN"}, "黑色"),
        ("r3_w_multi", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 迪通拿 瑞表 黑白 116500LN"}, "拼色"),
        ("r3_w_slash_multi", "lxa_market_products", {"category_name": "腕表", "brand_name": "LONGINES/浪琴", "title": "浪琴 康卡斯 瑞表 蓝/白 L3.781.4"}, "拼色"),
        ("r3_w_face", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 潜航者 瑞表 黑面 126610LN"}, "黑色"),
        ("r3_w_skeleton", "lxa_market_products", {"category_name": "腕表", "brand_name": "HUBLOT/宇舶", "title": "宇舶 经典融合 瑞表 镂空 511.NX.0170"}, "镂空"),
        ("r3_w_subname", "ahs_unmapped_sku_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 210.30.42.20.03.001 腕表", "sub_name": "瑞表 蓝色"}, "蓝色"),
        ("r3_w_prop_main", "std_sku_products", {"category_name": "腕表", "brand_name": "LONGINES/浪琴", "title": "浪琴 名匠 L2.628.4.78.3 腕表", "properties_map": {"主颜色": "白色"}}, "白色"),
        ("r3_w_blue_steel", "lxa_market_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 蓝色 精钢表壳 腕表"}, "蓝色"),
        ("r3_w_explicit_beats_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "LONGINES/浪琴", "title": "浪琴 名匠 蓝盘 黑色鳄鱼皮表带 腕表", "properties_map": {"主颜色": "黑色"}}, "蓝色"),
        ("r3_w_standalone_beats_strap", "lxa_market_products", {"category_name": "腕表", "brand_name": "IWC/万国", "title": "万国 柏涛菲诺 黑色鳄鱼皮表带 瑞表 白色 IW356501"}, "白色"),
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
        ("r3_w_neg_bezel", "std_sku_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 潜航者 精钢表壳 绿色陶瓷表圈 41mm 腕表"}),
        ("r3_w_neg_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "IWC/万国", "title": "万国 柏涛菲诺 精钢表壳 黑色鳄鱼皮表带 40mm 腕表"}),
        ("r3_w_neg_space_strap", "std_sku_products", {"category_name": "腕表", "brand_name": "IWC/万国", "title": "万国 柏涛菲诺 精钢表壳 黑色 表带 40mm 腕表"}),
        ("r3_w_neg_case", "std_sku_products", {"category_name": "腕表", "brand_name": "CARTIER/卡地亚", "title": "卡地亚 坦克 18K玫瑰金表壳 鳄鱼皮表带 腕表"}),
        ("r3_w_neg_18k_bare", "std_sku_products", {"category_name": "腕表", "brand_name": "PATEK PHILIPPE/百达翡丽", "title": "百达翡丽 古典表 18K玫瑰金 自动机械 39mm 腕表"}),
        ("r3_w_neg_bezel_bicolor", "std_sku_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 格林尼治 红蓝圈 精钢 40mm 腕表"}),
        ("r3_w_neg_twotone", "std_sku_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 日志型 间金 精钢18K黄金 36mm 自动机械腕表"}),
        ("r3_w_neg_hands", "std_sku_products", {"category_name": "腕表", "brand_name": "CARTIER/卡地亚", "title": "卡地亚 蓝气球 蓝钢指针 精钢 33mm 腕表"}),
        ("r3_w_neg_meter", "std_sku_products", {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 精钢 防水 300 米 自动机械腕表"}),
        ("r3_w_neg_khaki_series", "std_sku_products", {"category_name": "腕表", "brand_name": "HAMILTON/汉米尔顿", "series_name": "卡其野战", "title": "汉米尔顿 卡其野战 自动机械 38mm 腕表"}),
        ("r3_w_neg_blueballoon", "lxa_market_products", {"category_name": "腕表", "brand_name": "CARTIER/卡地亚", "title": "卡地亚 蓝气球 精钢 33mm 腕表"}),
        ("r3_w_neg_bare_mop", "lxa_market_products", {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 日志型 瑞表 珍珠母贝 126234"}),
        ("r3_w_neg_prop_strap_color", "std_sku_products", {"category_name": "腕表", "brand_name": "IWC/万国", "title": "万国 柏涛菲诺 精钢表壳 40mm 腕表", "properties_text": "表带颜色: 黑色; 表壳材质: 精钢"}),
        ("r3_w_neg_prop_strap_mat", "std_sku_products", {"category_name": "腕表", "brand_name": "IWC/万国", "title": "万国 柏涛菲诺 40mm 腕表", "properties_text": "表壳材质: 精钢; 表带材质: 黑色牛皮"}),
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
        ("r3_w_adv_recover", {"category_name": "腕表", "brand_name": "IWC", "title": "万国 柏涛菲诺 蓝盘 黑色鳄鱼皮表带 腕表"}, "蓝色"),
        ("r3_w_adv_strap_block", {"category_name": "腕表", "brand_name": "IWC", "title": "万国 柏涛菲诺 精钢表壳 黑色鳄鱼皮表带 腕表"}, None),
        ("r3_w_adv_bezel_block", {"category_name": "腕表", "brand_name": "ROLEX", "title": "劳力士 潜航者 精钢 绿色陶瓷表圈 腕表"}, None),
        ("r3_w_adv_prop_block", {"category_name": "腕表", "brand_name": "IWC", "title": "万国 柏涛菲诺 精钢 40mm 腕表", "properties_text": "表带颜色: 黑色"}, None),
        ("r3_w_adv_pearl_ok", {"category_name": "腕表", "brand_name": "LONGINES", "title": "浪琴 名匠 瑞表 珍珠白 L2.628.4 珍珠白"}, "白色"),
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


def test_v4_m1r3_gap2_jewelry_material_color_isolation_and_delimited_list() -> None:
    """M1R3 Gap 2 (A2 首饰.material): color-concat never leaks metal/material even under adversarial 9B; explicit delimited list wins R4.2 first item."""
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    empty_client = _make_r3_mock_client()

    # 1. Adversarial 9B tries to extract metal=玫瑰金 & material=贵金属 from color strings, or 小牛皮 instead of delimited list first item
    def _adv_jwl_9b(txt: str, _props: dict[str, Any]) -> dict[str, Any]:
        if "玫瑰金绿色" in txt and "合金/镀银/镀金,皮" in txt:
            return {
                "color": {"source_field": "title", "span": "玫瑰金绿色", "value": "拼色"},
                "metal": {"source_field": "title", "span": "玫瑰金", "value": "玫瑰金"},
                "material": {"source_field": "title", "span": "小牛皮", "value": "小牛皮"},
            }
        if any(k in txt for k in ("玫瑰金绿色", "玫瑰金墨绿色", "玫瑰金墨绿", "玫瑰金薄荷绿", "绿色玫瑰金", "玫瑰金/绿", "玫瑰金/墨绿", "玫瑰金绿")):
            sf = "properties_text" if "主颜色: 玫瑰金绿色" in txt and "经典 耳环" in txt else "title"
            return {
                "metal": {"source_field": sf, "span": "玫瑰金", "value": "玫瑰金"},
                "material": {"source_field": sf, "span": "玫瑰金", "value": "贵金属"},
            }
        if "小牛皮" in txt and any(k in txt for k in ("合金/镀银/镀金,皮", "合金/水钻", "合金/水晶", "合金/人造珍珠")):
            return {"material": {"source_field": "title", "span": "小牛皮", "value": "小牛皮"}}
        return {}

    adv_client = _make_r3_mock_client(_adv_jwl_9b)

    # Color concatenation isolation (both empty-9B and adversarial-9B)
    cc_items = [
        ("r3_j_cc1", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金绿色 耳环"}),
        ("r3_j_cc2", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金墨绿色 手镯"}),
        ("r3_j_cc3", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金墨绿 耳环"}),
        ("r3_j_cc4", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金薄荷绿 手镯"}),
        ("r3_j_cc5", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 绿色玫瑰金 项链"}),
        ("r3_j_cc6", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金/绿 耳环"}),
        ("r3_j_cc7", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金/墨绿 耳环"}),
        ("r3_j_cc8", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金绿 手镯"}),
        ("r3_j_cc_prop", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 经典 耳环", "properties_text": "主颜色: 玫瑰金绿色"}),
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

    # Positive protection: real precious metal + gemstone & enamel + color stay intact
    pos_cases = [
        ("r3_j_18k_mop", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels", "title": "梵克雅宝 18K玫瑰金白贝母 项链"}, "18K玫瑰金", "贵金属"),
        ("r3_j_rg_mop", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels", "title": "梵克雅宝 玫瑰金白贝母 项链"}, "玫瑰金", "贵金属"),
        ("r3_j_rg_onyx", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels", "title": "梵克雅宝 玫瑰金黑玛瑙 手链"}, "玫瑰金", "贵金属"),
        ("r3_j_enamel_green", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 珐琅绿色 手镯"}, None, "珐琅"),
        ("r3_j_r43_precious", {"category_name": "首饰", "brand_name": "CARTIER", "title": "卡地亚 18K玫瑰金 编织手链 18K玫瑰金/编织绳"}, "18K玫瑰金", "贵金属"),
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

    # Explicit delimited material list R4.2 first-item priority over earlier product-name material words (e.g. 小牛皮)
    list_cases = [
        ("r3_j_list_chanel", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 编织手链 合金/镀银/镀金,皮"}, "合金"),
        ("r3_j_list_cc_combo", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 玫瑰金绿色 小牛皮 编织手链 合金/镀银/镀金,皮"}, "合金"),
        ("r3_j_list_brass", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 皮革 编织手镯 黄铜/镀钯金,皮"}, "黄铜"),
        ("r3_j_list_plated", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 珍珠 项链 镀金/合金/人造珍珠"}, "镀金"),
        ("r3_j_list_rhinestone", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 手链 合金/水钻"}, "合金"),
        ("r3_j_list_crystal", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 手链 合金/水晶"}, "合金"),
        ("r3_j_list_faux_pearl", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 手链 合金/人造珍珠"}, "合金"),
        ("r3_j_list_subname", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 编织手链", "sub_name": "合金/镀银/镀金,皮"}, "合金"),
        ("r3_j_list_struct_prop", "std_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 编织手链", "properties_map": {"材质": "合金/镀银/镀金,皮"}}, "合金"),
        ("r3_j_list_pure_gems_keep", "ahs_unmapped_sku_products", {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 手链 珍珠/水晶"}, "小牛皮"),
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


def test_v4_m1r3_gap3_jewelry_series_gloss_strip_subseries_and_scorer() -> None:
    """M1R3 Gap 3 (A2 首饰.series): R6.2 CJK gloss strip, split parent+sub-series refinement, non-regression, and official attr_eval scoring."""
    from tools.attr_eval.lexicon import load_lexicon
    from tools.attr_eval.score import evaluate_suite

    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    empty_client = _make_r3_mock_client()

    def _adv_ser_9b(txt: str, _props: dict[str, Any]) -> dict[str, Any]:
        if "case_s1837_t1837makers" in txt:
            return {"series": {"source_field": "title", "span": "1837 Makers", "value": "1837 MAKERS"}}
        if "case_s1837_tmakers" in txt or "case_only_makers" in txt:
            return {"series": {"source_field": "title", "span": "Makers", "value": "Makers"}}
        if "case_s1837makers_t1837" in txt:
            return {"series": {"source_field": "title", "span": "1837", "value": "1837"}}
        if "Vintage Alhambra四叶幸运系列" in txt:
            return {"series": {"source_field": "title", "span": "Vintage Alhambra四叶幸运系列", "value": "Vintage Alhambra四叶幸运"}}
        if "Alhambra四叶幸运系列" in txt:
            return {"series": {"source_field": "title", "span": "Alhambra四叶幸运系列", "value": "Alhambra四叶幸运"}}
        if "Fiorever咏绽系列" in txt:
            return {"series": {"source_field": "title", "span": "Fiorever咏绽系列", "value": "Fiorever咏绽"}}
        if "case_conflict" in txt:
            return {"series": {"source_field": "title", "span": "Juste un Clou", "value": "Juste un Clou"}}
        return {}

    adv_client = _make_r3_mock_client(_adv_ser_9b)

    series_cases = [
        # R6.2 trailing CJK description gloss stripped to official lexicon concept
        ("r3_s_alh_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Alhambra四叶幸运系列 18K黄金 白贝母 项链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_vint_alh", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Vintage Alhambra四叶幸运系列 18K玫瑰金 红玉髓 手链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_sweet_alh", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Sweet Alhambra四叶幸运系列 18K黄金 耳钉"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_space_alh", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Alhambra 四叶幸运系列 18K黄金 项链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_cjk_alh", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 四叶幸运系列 18K黄金 项链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_struct_alh_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "series_name": "ALHAMBRA", "title": "梵克雅宝 Alhambra四叶幸运系列 18K黄金 项链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_struct_alh_vint", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "series_name": "ALHAMBRA", "title": "梵克雅宝 Vintage Alhambra四叶幸运系列 18K黄金 项链"}, "ok", "ALHAMBRA", "series_van_cleef_arpels_alhambra"),
        ("r3_s_fiorever", "std_sku_products", {"category_name": "首饰", "brand_name": "BVLGARI/宝格丽", "title": "宝格丽 Fiorever咏绽系列 18K白金 钻石 戒指"}, "ok", "Fiorever", "series_bvlgari_fiorever"),
        ("r3_s_stc", "std_sku_products", {"category_name": "首饰", "brand_name": "BVLGARI/宝格丽", "title": "宝格丽 Save the Children慈善款系列 925银 黑陶瓷 戒指"}, "ok", "SAVE THE CHILDREN", "series_bvlgari_save_the_children"),
        ("r3_s_frivole", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Frivole心形花朵系列 18K黄金 耳环"}, "ok", "Frivole", "series_van_cleef_arpels_frivole"),
        ("r3_s_1837_gloss", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "series_name": "1837双环系列", "title": "蒂芙尼 1837双环系列 925银 戒指"}, "ok", "1837®", "series_tiffany_1837"),
        # Split parent + sub-series (同实体细分取细)
        ("r3_s_1837_makers_text", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "title": "蒂芙尼 1837系列 925银 Makers 系列 项链 case_only_makers"}, "ok", "1837 MAKERS", "series_tiffany_1837_makers"),
        ("r3_s_1837_makers_s1837_t1837m", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "series_name": "1837", "title": "蒂芙尼 1837 Makers 925银 项链 case_s1837_t1837makers"}, "ok", "1837 MAKERS", "series_tiffany_1837_makers"),
        ("r3_s_1837_makers_s1837_tm", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "series_name": "1837", "title": "蒂芙尼 1837系列 925银 Makers 系列 项链 case_s1837_tmakers"}, "ok", "1837 MAKERS", "series_tiffany_1837_makers"),
        ("r3_s_1837_makers_s1837m_t1837", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "series_name": "1837 MAKERS", "title": "蒂芙尼 1837系列 925银 项链 case_s1837makers_t1837"}, "ok", "1837 MAKERS", "series_tiffany_1837_makers"),
        ("r3_s_serpenti_viper", "std_sku_products", {"category_name": "首饰", "brand_name": "BVLGARI/宝格丽", "title": "宝格丽 Serpenti系列 18K玫瑰金 Viper 系列 手镯"}, "ok", "SERPENTI VIPER", "series_bvlgari_serpenti_viper"),
        ("r3_s_josephine_aigrette", "std_sku_products", {"category_name": "首饰", "brand_name": "CHAUMET/尚美巴黎", "title": "尚美巴黎 Joséphine系列 18K白金 Aigrette 系列 戒指"}, "ok", "Joséphine Aigrette", "series_chaumet_jos_phine_aigrette"),
        ("r3_s_perlee_sig", "std_sku_products", {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Perlée系列 18K玫瑰金 Signature 系列 手镯"}, "ok", "Perlée signature", "series_van_cleef_arpels_perl_e_signature"),
        # Non-regression: parent alone, watch BIG BANG灵魂, true series conflict
        ("r3_s_1837_only", "std_sku_products", {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "title": "蒂芙尼 1837系列 925银 窄版戒指"}, "ok", "1837®", "series_tiffany_1837"),
        ("r3_s_watch_bigbang_soul", "xbiao_watch_products", {"brand_name": "HUBLOT/宇舶", "series_name": "BIG BANG灵魂", "title": "宇舶 BIG BANG灵魂系列 钛金属 腕表"}, "ok", "BIG BANG灵魂", "series_hublot_big_bang灵魂"),
        ("r3_s_conflict", "std_sku_products", {"category_name": "首饰", "brand_name": "CARTIER/卡地亚", "series_name": "LOVE", "title": "卡地亚 Juste un Clou 18K玫瑰金 手镯 case_conflict"}, "unverifiable", None, None),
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
    from tools.attr_eval.schema import GoldRecord, GoldSlot, validate_prediction_record

    lex_dir = Path(__file__).resolve().parents[1] / "docs" / "attr-vocab" / "v3"
    lex = load_lexicon(lex_dir)

    def _gslot(attr: str, val: str, cat: str, brand_cid: str | None = None) -> GoldSlot:
        if val == "MISSING":
            return GoldSlot(status="missing", evidence_type="none")
        lr = lex.lookup(attr, val, category=cat, brand_concept_id=brand_cid)
        assert lr.matched and lr.concept_id, f"Gold lookup failed: {cat}.{attr}={val!r}"
        return GoldSlot(status="value", concept_id=lr.concept_id, evidence_type="text")

    eval_defs = [
        (
            {"recordId": "ev_hn1", "sourceDataset": "lxa_market_products", "item": {"category_name": "箱包", "title": "路易威登 原装防尘袋 眼镜盒"}, "images": []},
            GoldRecord(record_id="ev_hn1", role="hard_negative", stratum="dev_hn", category_concept_id="cat_non_target", is_hard_negative=True, attributes={}),
        ),
        (
            {"recordId": "ev_w1", "sourceDataset": "lxa_market_products", "item": {"category_name": "腕表", "brand_name": "OMEGA/欧米茄", "title": "欧米茄 海马 瑞表 蓝色 210.30.42.20.03.001 蓝色"}, "images": []},
            GoldRecord(record_id="ev_w1", role="positive", stratum="腕表", category_concept_id="cat_watch", attributes={"brand": _gslot("brand", "欧米茄", "腕表"), "dial_color": _gslot("dial_color", "蓝色", "腕表")}),
        ),
        (
            {"recordId": "ev_w2", "sourceDataset": "std_sku_products", "item": {"category_name": "腕表", "brand_name": "ROLEX/劳力士", "title": "劳力士 潜航者 精钢表壳 绿色陶瓷表圈 41mm 腕表"}, "images": []},
            GoldRecord(record_id="ev_w2", role="positive", stratum="腕表", category_concept_id="cat_watch", attributes={"brand": _gslot("brand", "劳力士", "腕表"), "dial_color": _gslot("dial_color", "MISSING", "腕表")}),
        ),
        (
            {"recordId": "ev_j1", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "HERMES", "title": "爱马仕 玫瑰金绿色 耳环"}, "images": []},
            GoldRecord(record_id="ev_j1", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "爱马仕", "首饰/饰品"), "material": _gslot("material", "MISSING", "首饰/饰品"), "metal": _gslot("metal", "MISSING", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j2", "sourceDataset": "ahs_unmapped_sku_products", "item": {"category_name": "首饰", "brand_name": "CHANEL", "title": "香奈儿 小牛皮 编织手链 合金/镀银/镀金,皮"}, "images": []},
            GoldRecord(record_id="ev_j2", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "香奈儿", "首饰/饰品"), "material": _gslot("material", "合金", "首饰/饰品"), "metal": _gslot("metal", "MISSING", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j3", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "Van Cleef & Arpels/梵克雅宝", "title": "梵克雅宝 Alhambra四叶幸运系列 18K黄金 白贝母 项链"}, "images": []},
            GoldRecord(record_id="ev_j3", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "梵克雅宝", "首饰/饰品"), "series": _gslot("series", "ALHAMBRA", "首饰/饰品", "brand_van_cleef_arpels"), "material": _gslot("material", "贵金属", "首饰/饰品"), "metal": _gslot("metal", "18K黄金", "首饰/饰品")}),
        ),
        (
            {"recordId": "ev_j4", "sourceDataset": "std_sku_products", "item": {"category_name": "首饰", "brand_name": "TIFFANY & CO./蒂芙尼", "title": "蒂芙尼 1837系列 925银 Makers 系列 项链"}, "images": []},
            GoldRecord(record_id="ev_j4", role="positive", stratum="首饰/饰品", category_concept_id="cat_jewelry", attributes={"brand": _gslot("brand", "蒂芙尼", "首饰/饰品"), "series": _gslot("series", "1837 MAKERS", "首饰/饰品", "brand_tiffany"), "material": _gslot("material", "银", "首饰/饰品"), "metal": _gslot("metal", "925银", "首饰/饰品")}),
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
