"""Unit and persistence tests for single-pass WeMM-Ecom-35B strict audit engine & same-style exclusions."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from backend.parsed_items_inspector import (
    _compute_same_style_signature,
    get_parsed_item_detail,
    list_parsed_items,
)
from product_intel.model_client import ChatCompletionResult, ModelClient
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import run_single_v4
from product_intel.v4_m2_release import build_base_m2_release_from_lexicon
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir, load_v4_profile_from_store
from product_intel.v4_single_pass_vlm import (
    SINGLE_PASS_CATEGORY_SCHEMA,
    clean_single_pass_output,
)

VISUAL_PROFILE_DIR = Path(__file__).resolve().parents[1] / "product_intel" / "profiles" / "v4" / "visual"


def test_clean_single_pass_output_guardrails_and_new_slots():
    parsed = {
        "visual": "一块银色精钢表壳配珍珠母贝表盘和棕色皮带的腕表。",
        "category": "腕表",
        "attributes": {
            "brand": {"v": "百年灵", "e": "text_confirmed", "t": "百年灵", "i": "百年灵"},
            "series": {"v": "百年灵暂无", "e": "text_only", "t": "百年灵暂无"},
            "model_code": {"v": "F", "e": "text_only", "t": "F"},
            "case_color": {"v": "玫瑰金色金属", "e": "image_direct", "i": "玫瑰金色金属"},
            "dial_material": {"v": "珍珠母贝", "e": "text_confirmed", "t": "珍珠母贝", "i": "珍珠母贝"},
            "strap_material": {"v": "母牛皮", "e": "text_confirmed", "t": "母牛皮"},
            "water_resistance": {"v": "200m", "e": "image_direct", "i": "200m"},
            "case_diameter_mm": {"v": "38.5mm", "e": "text_only", "t": "38.5mm"},
        },
        "conflicts": [
            {"attr": "case_material", "text": "精钢", "image": "玫瑰金色金属", "rec": "玫瑰金色金属", "reason": "表壳实图为玫瑰金色"},
            {"attr": "water_resistance", "text": "50m", "image": "看不清", "rec": "50m", "reason": "不可见"},
        ],
        "hints": [
            {"attr": "series", "v": "机械计时", "reason": "表圈设计符合机械计时特征"},
            {"attr": "dial_material", "v": "珍珠母贝", "reason": "已有正式槽，应去重"},
        ],
    }
    cat, vis, attrs, conflicts, hints = clean_single_pass_output(
        parsed,
        raw_text="title: 百年灵 珍珠母贝 母牛皮 38.5mm",
        used_image=True,
    )
    assert cat == "腕表"
    assert "珍珠母贝" in vis
    assert "series" not in attrs  # 百年灵暂无 filtered
    assert "model_code" not in attrs  # F filtered
    assert attrs["case_color"]["value"] == "玫瑰金色"  # stripped trailing 金属
    assert attrs["dial_material"]["value"] == "珍珠母贝"
    assert attrs["strap_material"]["value"] == "母牛皮"  # raw domain term preserved
    assert "water_resistance" not in attrs  # blocked hallucinated image_direct hidden spec
    assert attrs["case_diameter_mm"]["value"] == "38.5mm"
    assert len(conflicts) == 1 and conflicts[0]["attr"] == "case_material"
    assert len(hints) == 1 and hints[0]["attr"] == "series" and hints[0]["value"] == "机械计时"


def test_clean_single_pass_blocks_heel_in_shaft_and_waist_in_neckline():
    shoe_parsed = {
        "visual": "平底黑色凉鞋",
        "category": "鞋靴",
        "attributes": {
            "brand": {"v": "HERMES", "e": "text_only"},
            "shoe_style": {"v": "凉鞋", "e": "text_confirmed"},
            "heel_height": {"v": "平底", "e": "image_direct"},
            "shaft_height": {"v": "平底", "e": "image_direct"},
        },
    }
    _, _, sattrs, _, _ = clean_single_pass_output(shoe_parsed, raw_text="HERMES 凉鞋", used_image=True)
    assert sattrs["heel_height"]["value"] == "平底"
    assert "shaft_height" not in sattrs

    apparel_parsed = {
        "visual": "高腰黑色半身裙",
        "category": "服装",
        "attributes": {
            "apparel_style": {"v": "半身裙", "e": "text_confirmed"},
            "neckline": {"v": "高腰", "e": "image_direct"},
        },
    }
    _, _, aattrs, _, _ = clean_single_pass_output(apparel_parsed, raw_text="高腰半身裙", used_image=True)
    assert "neckline" not in aattrs


def test_same_style_signature_excludes_sku_sizes_and_season_year():
    base_attrs = {
        "brand": {"status": "ok", "value": "HERMES/爱马仕"},
        "shoe_style": {"status": "ok", "value": "平底凉鞋"},
        "color": {"status": "ok", "value": "黑色"},
        "material": {"status": "ok", "value": "母牛皮"},
    }
    s37, _ = _compute_same_style_signature("鞋靴", {**base_attrs, "shoe_size": {"status": "ok", "value": "37"}}, {})
    s38, _ = _compute_same_style_signature("鞋靴", {**base_attrs, "shoe_size": {"status": "ok", "value": "38"}}, {})
    assert s37 is not None and s37 == s38

    bag_base = {"brand": {"status": "ok", "value": "CHANEL"}, "bag_style": {"status": "ok", "value": "单肩包"}}
    b21, _ = _compute_same_style_signature("箱包", {**bag_base, "production_year": {"status": "ok", "value": "2021"}}, {})
    b23, _ = _compute_same_style_signature("箱包", {**bag_base, "production_year": {"status": "ok", "value": "2023"}}, {})
    assert b21 is not None and b21 == b23
    assert "配饰" not in SINGLE_PASS_CATEGORY_SCHEMA
    assert len(SINGLE_PASS_CATEGORY_SCHEMA["腕表"]) == 43
    assert len(SINGLE_PASS_CATEGORY_SCHEMA["鞋靴"]) == 25
    assert len(SINGLE_PASS_CATEGORY_SCHEMA["箱包"]) == 25
    assert len(SINGLE_PASS_CATEGORY_SCHEMA["首饰/饰品"]) == 29
    assert len(SINGLE_PASS_CATEGORY_SCHEMA["服装"]) == 33


class _StubSinglePassModelClient(ModelClient):
    def __init__(self, settings: dict[str, Any], responses: list[dict[str, Any]]):
        super().__init__(settings)
        self._responses = list(responses)
        self.calls = 0

    async def chat_completion(self, **kwargs):
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        payload = self._responses[idx]
        content = json.dumps(payload, ensure_ascii=False)
        return ChatCompletionResult(
            content=content,
            reasoning="",
            parsedJson=payload,
            model="tencent/WeMM-Ecom-35B-A3B-FP8",
            tier="default",
            thinkingMode=False,
            finishReason="stop",
            retriedForTruncation=False,
            usage={"prompt_tokens": 400, "completion_tokens": 180, "total_tokens": 580},
            latencyMs=12.0,
            requestPayload={},
        )


def test_single_pass_vlm_persists_raw_groups_conflicts_hints_and_5th_dataset(tmp_path: Path):
    store = ProductIntelStore(tmp_path / "pi.db")
    bundle = load_v4_bundle_from_dir(VISUAL_PROFILE_DIR)
    prof, _ = import_v4_bundle_to_store(store, bundle, import_bindings=True, import_vocab=False)
    pid = str(prof["id"])
    compiled = load_v4_profile_from_store(store, pid)
    m2_rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)

    settings = store.update_settings({
        "engineMode": "v4",
        "disableCpuRules": True,
        "singlePassVlm": True,
        "singlePassAuditMode": "strict",
        "imageMaxEdgePx": 1024,
        "defaultModel": {"baseUrl": "http://127.0.0.1:18000/v1", "model": "tencent/WeMM-Ecom-35B-A3B-FP8"},
    })
    assert settings["singlePassVlm"] is True
    assert settings["singlePassAuditMode"] == "strict"
    assert settings["imageMaxEdgePx"] == 1024

    fake_json = {
        "visual": "一只浅粉藕色菱格小金球单肩包，翻盖开合。",
        "category": "箱包",
        "attributes": {
            "brand": {"v": "CHANEL/香奈儿", "e": "text_confirmed", "t": "CHANEL", "i": "CHANEL"},
            "color": {"v": "深红色", "e": "conflict", "t": "深红色", "i": "粉藕色"},
            "exterior_material": {"v": "母牛皮", "e": "text_confirmed", "t": "母牛皮"},
            "pattern": {"v": "菱格", "e": "image_direct", "i": "菱格"},
            "closure_type": {"v": "翻盖", "e": "image_direct", "i": "翻盖"},
        },
        "conflicts": [
            {"attr": "color", "text": "深红色", "image": "粉藕色", "rec": "粉藕色", "reason": "实图为粉藕色"}
        ],
        "hints": [
            {"attr": "series", "v": "21B小金球", "reason": "链条挂有标志性金球"}
        ],
    }
    tiny_png_b64 = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    client = _StubSinglePassModelClient(settings, [fake_json])
    rec = {
        "recordId": "rec_spv_1",
        "sourceDataset": "ahs_unmapped_sku_products",
        "item": {"title": "CHANEL 21B 深红色 母牛皮 单肩包"},
        "images": [tiny_png_b64],
    }
    res = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record=rec,
            model_client=client,
            store=store,
            persist_result=True,
            compact_trace=True,
            m2_release=m2_rel,
            planning_release=m2_rel,
        )
    )
    assert res["status"] == "ok"
    assert res["category"] == "箱包"
    assert res["groups"]["exterior_material"]["canonicalName"] == "母牛皮"
    assert res["groups"]["exterior_material"]["ruleKind"] == "model_raw"

    listed = list_parsed_items(store, profile_id=pid)
    assert listed["total"] == 1
    row0 = listed["items"][0]
    assert row0["stats"]["conflictCount"] == 1
    assert row0["stats"]["hintCount"] == 1
    assert any(a["code"] == "exterior_material" and a["canonicalValue"] == "母牛皮" for a in row0["coreAttributes"])

    detail = get_parsed_item_detail(store, item_id=row0["id"])
    assert detail["singlePassAudit"] is not None
    assert detail["singlePassAudit"]["conflicts"][0]["rec"] == "粉藕色"
    assert detail["singlePassAudit"]["knowledgeHints"][0]["value"] == "21B小金球"
    assert any(r["code"] == "pattern" and r["label"] == "图案" and r["displayValue"] == "菱格" for r in detail["attributeMatrix"])

    # Also verify pure-text 5th dataset record runs cleanly without images
    rec_text = {
        "recordId": "rec_spv_5th",
        "sourceDataset": "dw_saas_dwd_ahs_sku_spu_info",
        "item": {"ahs_sku_name": "Birkin 30 鳄鱼皮 金扣", "ahs_brand_name": "HERMES/爱马仕", "ahs_category_name": "箱包"},
        "images": [],
    }
    res5 = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record=rec_text,
            model_client=client,
            store=store,
            persist_result=True,
            compact_trace=True,
            m2_release=m2_rel,
            planning_release=m2_rel,
        )
    )
    assert res5["status"] == "ok"
    assert res5["trace"]["singlePassVlm"]["usedImage"] is False
    assert "dial_material" in {c for c, _ in SINGLE_PASS_CATEGORY_SCHEMA["腕表"]}


def test_raw_group_entry_prevents_chunk_alias_collision():
    from product_intel.v4_single_pass_vlm import _raw_group_entry

    g1 = _raw_group_entry(attr_code="brand", canonical_name="Cartier/卡地亚", raw_alias="Cartier/卡地亚")
    g2 = _raw_group_entry(attr_code="brand", canonical_name="卡地亚", raw_alias="Cartier/卡地亚")
    assert g1["groupCode"] != g2["groupCode"]
    assert g1["normalizedAlias"] != g2["normalizedAlias"]
