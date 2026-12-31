"""Unit tests for model-first (disableCpuRules=True) extraction and full extracted attribute chips."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
from typing import Any

from backend.parsed_items_inspector import list_parsed_items
from product_intel.model_client import ChatCompletionResult
from product_intel.store import ProductIntelStore
from product_intel.v4_dispatch import model_contract
from product_intel.v4_engine import run_single_v4
from product_intel.v4_m2_release import build_base_m2_release_from_lexicon
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir, load_v4_profile_from_store

ROOT = Path(__file__).resolve().parents[1]
VISUAL_PROFILE_DIR = ROOT / "product_intel" / "profiles" / "v4" / "visual"


class _FakeModelClient:
    """Minimal mock model client for single-model 35B disableCpuRules mode."""

    def __init__(self, responses: list[dict[str, Any]], *, model: str = "tencent/WeMM-Ecom-35B-A3B-FP8") -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.model = model
        self.replay_bundle = None
        self.replay_mode = "off"
        self.settings = {
            "defaultModel": {"model": model, "baseUrl": "http://127.0.0.1:18010/v1", "enabled": True},
            "advancedModel": {"model": "", "baseUrl": "", "enabled": False, "enableThinking": False},
            "disableCpuRules": True,
        }

    def has_secondary_model(self) -> bool:
        return False

    async def chat_completion(self, **kwargs: Any) -> ChatCompletionResult:
        self.calls.append(dict(kwargs))
        if not self._responses:
            raise AssertionError(f"Unexpected extra model call: {kwargs}")
        payload = self._responses.pop(0)
        before_send = kwargs.get("before_send")
        if callable(before_send):
            before_send("fake-digest")
        return ChatCompletionResult(
            content="",
            reasoning="",
            parsedJson=payload,
            model=self.model,
            tier=kwargs.get("tier", "default"),
            thinkingMode=False,
            finishReason="stop",
            retriedForTruncation=False,
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            latencyMs=12.0,
            requestPayload={},
        )


def _seed_v4_store(tmp_path: Path):
    store = ProductIntelStore(tmp_path / "pi.db")
    bundle = load_v4_bundle_from_dir(VISUAL_PROFILE_DIR)
    profile, _ = import_v4_bundle_to_store(store, bundle, import_bindings=True, import_vocab=False)
    pid = str(profile["id"])
    compiled = load_v4_profile_from_store(store, pid)
    m2_rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)
    return store, pid, compiled, m2_rel


def test_model_contract_allows_single_35b_when_disable_cpu_rules():
    settings = {
        "defaultModel": {
            "model": "tencent/WeMM-Ecom-35B-A3B-FP8",
            "baseUrl": "http://127.0.0.1:18010/v1",
            "enabled": True,
            "enableThinking": False,
            "enablePrefixCacheOrdering": True,
            "samplingOverride": {"temperature": 0.0},
        },
        "advancedModel": {
            "model": "",
            "baseUrl": "",
            "enabled": False,
            "enableThinking": False,
            "enablePrefixCacheOrdering": True,
            "samplingOverride": {},
        },
        "disableCpuRules": True,
    }
    contract = model_contract(settings)
    assert contract["disableCpuRules"] is True
    assert contract["defaultModel"]["model"] == "tencent/WeMM-Ecom-35B-A3B-FP8"


def test_disable_cpu_rules_bypasses_cpu_route_structured_lock_and_identifier_scan(tmp_path: Path):
    store, pid, compiled, m2_rel = _seed_v4_store(tmp_path)

    bag_branch = compiled.branches_by_category["箱包"]
    text_response: dict[str, Any] = {}
    for attr in bag_branch.effective_attrs:
        code = str(attr["code"])
        if attr.get("multiValue"):
            text_response[code] = {"source_field": "", "span": "", "values": []}
        else:
            text_response[code] = {"source_field": "", "span": "", "value": None}

    # Model extracts true semantics: 24.13 is dimensions_cm, NOT model_code!
    # Leave color missing so we also verify visual admission marks it absent for 35B vision completion.
    text_response["brand"] = {"source_field": "title", "span": "圣罗兰", "value": "圣罗兰"}
    text_response["bag_style"] = {"source_field": "title", "span": "单肩包", "value": "单肩包"}
    text_response["material"] = {"source_field": "title", "span": "牛皮", "value": "牛皮"}
    text_response["dimensions_cm"] = {"source_field": "title", "span": "24.13", "value": "24.13cm"}

    route_response = {
        "saleObject": "单肩包",
        "evidence": "单肩包",
        "relation": "whole_product",
        "category": "箱包",
        "textImageConflict": False,
        "confidence": "high",
    }

    client = _FakeModelClient([route_response, text_response])
    record = {
        "recordId": "rec_2413",
        "sourceDataset": "ahs_unmapped_sku_products",
        "text": "圣罗兰 Cassandra 经典款 单肩包 牛皮 黑色 24.13",
        "item": {
            "title": "圣罗兰 Cassandra 经典款 单肩包 牛皮 黑色 24.13",
            "category_name": "箱包",
        },
        "images": [],
    }

    res = asyncio.run(
        run_single_v4(
            compiled=compiled,
            record=record,
            model_client=client,
            m2_release=m2_rel,
            use_images=False,
            allow_visual_routing=False,
            allow_visual_completion=False,
            disable_cpu_rules=True,
        )
    )

    assert res["status"] == "ok"
    assert res["category"] == "箱包"
    # Routed directly by the primary 35B model, NOT intercepted by CPU route!
    assert res["trace"]["route"]["method"] == "model_text"
    assert res["trace"]["route"]["trace"]["cpuShadow"]["resolved"] is True
    assert res["trace"]["disableCpuRules"] is True
    # Model called twice with tier="default" (route + text extract), zero 4B dependency
    assert len(client.calls) == 2
    assert all(c["tier"] == "default" for c in client.calls)
    # 24.13 must stay in dimensions_cm and NEVER be scraped into model_code by identifier_scan!
    assert res["attributes"]["dimensions_cm"]["status"] == "ok"
    assert "24.13" in str(res["attributes"]["dimensions_cm"]["value"])
    assert res["attributes"]["model_code"]["status"] == "missing"
    assert res["attributes"]["bag_style"]["status"] == "ok"
    assert res["attributes"]["material"]["status"] == "ok"
    assert res["attributes"]["color"]["status"] == "missing"
    # Missing visual slots (color) must be marked absent so visual completion can run cleanly
    assert res["trace"]["extract"]["visualEvidence"]["color"]["state"] == "absent"
    assert res["trace"]["extract"]["visualEvidence"]["bag_style"]["state"] == "present"


def test_parsed_items_list_returns_all_extracted_attributes_without_5_cap(tmp_path: Path):
    store, pid, compiled, _ = _seed_v4_store(tmp_path)

    attrs = {
        "brand": {"code": "brand", "status": "ok", "value": "Louis Vuitton", "rawValue": "LV", "source": "text"},
        "bag_style": {"code": "bag_style", "status": "ok", "value": "单肩包", "rawValue": "单肩包", "source": "text"},
        "color": {"code": "color", "status": "ok", "value": "粉色", "rawValue": "粉色", "source": "text"},
        "material": {"code": "material", "status": "ok", "value": "牛皮", "rawValue": "牛皮", "source": "text"},
        "dimensions_cm": {"code": "dimensions_cm", "status": "ok", "value": "15.5cm", "rawValue": "15.5", "source": "text"},
        "hardware_color": {"code": "hardware_color", "status": "ok", "value": "金色", "rawValue": "金色", "source": "image"},
        "size_class": {"code": "size_class", "status": "ok", "value": "迷你", "rawValue": "迷你", "source": "text"},
        "season_year": {"code": "season_year", "status": "ok", "value": "2024", "rawValue": "2024", "source": "text"},
    }
    groups = {
        code: [{"canonicalName": slot["value"], "status": "active", "isPendingOov": False}]
        for code, slot in attrs.items()
    }
    groups["series"] = [{"canonicalName": "编码老花款", "rawAlias": "编码老花款", "status": "pending", "isPendingOov": True}]

    now = "2026-12-30T12:00:00+00:00"
    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO pi_items (
                id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                content_hash, input_text, bound_fields_json, input_images_json,
                routed_category, status, attributes_json, groups_json, oov_evidences_json,
                trace_json, image_triggered, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                "item_all_attrs",
                pid,
                compiled.profile_version,
                "ik_all_attrs",
                "ahs_unmapped_sku_products",
                "rec_all_attrs",
                "ch_all_attrs",
                "LV 老花 单肩包 牛皮 粉色 15.5 迷你 2024 编码老花款",
                json.dumps({"title": "LV 老花 单肩包 牛皮 粉色 15.5 迷你 2024 编码老花款"}, ensure_ascii=False),
                json.dumps([], ensure_ascii=False),
                "箱包",
                "completed",
                json.dumps(attrs, ensure_ascii=False),
                json.dumps(groups, ensure_ascii=False),
                json.dumps([{"attrCode": "series", "rawValue": "编码老花款", "missReason": "lexicon_oov"}], ensure_ascii=False),
                json.dumps({"engine": "v4", "disableCpuRules": True, "calls": {"calls9bText": 1, "calls9bVisual": 1, "calls4b": 1}}, ensure_ascii=False),
                now,
                now,
            ),
        )

    resp = list_parsed_items(store, profile_id=pid, limit=10, offset=0)
    assert resp["total"] == 1
    chips = resp["items"][0]["coreAttributes"]
    codes = [c["code"] for c in chips]
    # All 8 resolved attributes + 1 pending_oov attribute must be returned without truncation
    assert len(chips) == 9
    for expected in ("brand", "bag_style", "color", "material", "dimensions_cm", "hardware_color", "size_class", "season_year", "series"):
        assert expected in codes
    series_chip = next(c for c in chips if c["code"] == "series")
    assert series_chip["isPendingOov"] is True
