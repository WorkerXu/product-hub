"""Regression & E2E tests for M2 point fixes:
1. --export-group-index contract parity with read-only tools.attr_eval (A12, A6, A7, A10).
2. R6.5 brand logo marks & pattern words non-series filter + 3.0.9 retired_concepts (pure CPU, zero hardcoding).
3. Replay bundle v2 request immutability & M1/M2 replay parity.
4. scripts/build_m2_release.py 3.0.9 build entry with equivalence, parameterized nickname_surfaces, approved decisions,
   and release summary containing lexicon version + R6.5 rule SHA-256.

All fixtures are strictly fictional (Velmont, Kestrel, Solara, VV Aurora, 双V/VV, 鱼鳞纹, 海鸥, 小篮子).
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

import httpx
import pytest

from product_intel.model_client import ModelClient
from product_intel.offline_eval import run_offline_eval_v4
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import run_batch_v4
from product_intel.v4_export import (
    export_v4_group_index_from_sqlite,
    export_v4_predictions_jsonl,
)
from product_intel.v4_grouping import apply_v4_m2_grouping
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_lexicon import V4PublicLexicon
from product_intel.v4_m2_release import (
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    load_m2_release,
)
from product_intel.v4_m2_release_builder import build_m2_candidate_release
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    compile_v4_bundle,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from scripts.build_m2_release import main as build_m2_release_main
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.lexicon import load_equivalence_table, load_lexicon
from tools.attr_eval.schema import (
    load_gold_jsonl,
    load_predictions_jsonl,
    parse_a12_cases,
    parse_group_index,
)
from tools.attr_eval.score import score_a6_a7, score_a10, score_a12


# ------------------------------------------------------------------------------
# Fictional 3.0.8 (no R6.5) & 3.0.9 (with R6.5 + retired_concepts) bundle helpers
# ------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _syn_entries(canonical: str, synonyms: list[str]) -> list[dict[str, Any]]:
    out = [{"surface": canonical, "normalized_key": canonical.lower().strip(), "is_canonical": True}]
    for s in synonyms:
        out.append({"surface": s, "normalized_key": s.lower().strip(), "is_canonical": False})
    return out


def _write_fictional_lexicon(
    dest_dir: Path,
    *,
    version: str = "3.0.9",
    include_r65: bool = True,
    retire_velmont_vv: bool = True,
    remove_pattern_synonym: bool = True,
    include_equivalence: bool = True,
) -> Path:
    """Create a complete official-format v3 lexicon bundle verified by both V4PublicLexicon and tools.attr_eval."""
    dest_dir.mkdir(parents=True, exist_ok=True)

    aurora_synonyms = ["极光", "Aurora"]
    if not remove_pattern_synonym:
        aurora_synonyms.append("波点花纹")

    velmont_vv_concept = {
        "concept_id": "series_velmont_vv_retired",
        "canonical_name": "双V",
        "synonyms": ["VV", "经典双V"],
        "synonym_entries": _syn_entries("双V", ["VV", "经典双V"]),
        "applicable_attrs": ["series"],
        "applicable_categories": ["箱包"],
        "brand_scope": ["brand_velmont"],
        "requires_brand_scope": True,
        "export_global_key": False,
    }

    concepts: list[dict[str, Any]] = [
        {
            "concept_id": "cat_bag",
            "canonical_name": "箱包",
            "synonyms": ["包包", "手袋"],
            "synonym_entries": _syn_entries("箱包", ["包包", "手袋"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["箱包"],
        },
        {
            "concept_id": "cat_watch",
            "canonical_name": "腕表",
            "synonyms": ["手表"],
            "synonym_entries": _syn_entries("腕表", ["手表"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "cat_non_target",
            "canonical_name": "非主品类",
            "synonyms": [],
            "synonym_entries": _syn_entries("非主品类", []),
            "applicable_attrs": ["category"],
            "applicable_categories": ["非主品类"],
        },
        {
            "concept_id": "brand_velmont",
            "canonical_name": "Velmont",
            "synonyms": ["维蒙特"],
            "synonym_entries": _syn_entries("Velmont", ["维蒙特"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "腕表"],
        },
        {
            "concept_id": "brand_kestrel",
            "canonical_name": "Kestrel",
            "synonyms": ["隼途"],
            "synonym_entries": _syn_entries("Kestrel", ["隼途"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "腕表"],
        },
        {
            "concept_id": "brand_solara",
            "canonical_name": "Solara",
            "synonyms": ["索拉"],
            "synonym_entries": _syn_entries("Solara", ["索拉"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "腕表"],
        },
        {
            "concept_id": "bag_style_handbag",
            "canonical_name": "手提包",
            "synonyms": ["拎包"],
            "synonym_entries": _syn_entries("手提包", ["拎包"]),
            "applicable_attrs": ["bag_style"],
            "applicable_categories": ["箱包"],
        },
        {
            "concept_id": "bag_style_tote",
            "canonical_name": "托特包",
            "synonyms": ["购物袋"],
            "synonym_entries": _syn_entries("托特包", ["购物袋"]),
            "applicable_attrs": ["bag_style"],
            "applicable_categories": ["箱包"],
        },
        {
            "concept_id": "series_velmont_aurora",
            "canonical_name": "VV Aurora",
            "synonyms": aurora_synonyms,
            "synonym_entries": _syn_entries("VV Aurora", aurora_synonyms),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_velmont_aurora_alt",
            "canonical_name": "极光老款",
            "synonyms": ["极光旧名"],
            "synonym_entries": _syn_entries("极光老款", ["极光旧名"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_velmont_basket",
            "canonical_name": "Velmont Basket",
            "synonyms": [],
            "synonym_entries": _syn_entries("Velmont Basket", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_basket",
            "canonical_name": "Kestrel Basket",
            "synonyms": [],
            "synonym_entries": _syn_entries("Kestrel Basket", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_vv",
            "canonical_name": "VV",
            "synonyms": ["双V"],
            "synonym_entries": _syn_entries("VV", ["双V"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_velmont_tide",
            "canonical_name": "潮汐",
            "synonyms": [],
            "synonym_entries": _syn_entries("潮汐", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_tide",
            "canonical_name": "浪潮",
            "synonyms": [],
            "synonym_entries": _syn_entries("浪潮", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "func_date",
            "canonical_name": "日期显示",
            "synonyms": ["日历"],
            "synonym_entries": _syn_entries("日期显示", ["日历"]),
            "applicable_attrs": ["functions"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "func_chrono",
            "canonical_name": "计时",
            "synonyms": ["码表"],
            "synonym_entries": _syn_entries("计时", ["码表"]),
            "applicable_attrs": ["functions"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "color_black",
            "canonical_name": "黑色",
            "synonyms": ["黑"],
            "synonym_entries": _syn_entries("黑色", ["黑"]),
            "applicable_attrs": ["color", "dial_color"],
            "applicable_categories": ["箱包", "腕表"],
        },
        {
            "concept_id": "mat_leather",
            "canonical_name": "皮革",
            "synonyms": [],
            "synonym_entries": _syn_entries("皮革", []),
            "applicable_attrs": ["material"],
            "applicable_categories": ["箱包"],
        },
    ]

    retired_concepts: list[dict[str, Any]] = []
    if retire_velmont_vv:
        retired_concepts.append(velmont_vv_concept)
    else:
        concepts.append(velmont_vv_concept)

    for c in concepts + retired_concepts:
        c.setdefault(
            "attr_category_scope",
            {a: list(c.get("applicable_categories") or []) for a in (c.get("applicable_attrs") or [])},
        )

    concepts_doc: dict[str, Any] = {
        "version": version,
        "normalization_rule": "R9.1",
        "id_mappings": {},
        "hierarchy_edges": [],
        "concepts": concepts,
    }
    if retired_concepts:
        concepts_doc["retired_concepts"] = retired_concepts

    open_rules_doc: dict[str, Any] = {
        "version": version,
        "open_attributes": {
            "model_code": {
                "eval_bucket": "A2/A3",
                "categories": ["箱包", "腕表"],
                "evidence_policy": "text_or_structured_only",
                "rule_refs": ["R9.1"],
                "validation_regex": r"^(?=.*[a-z1-9])(?:[a-z0-9][a-z0-9 ./\-_]*[a-z0-9]|[a-z0-9]{2,})$",
            },
            "case_diameter_mm": {
                "eval_bucket": "A4",
                "categories": ["腕表"],
                "evidence_policy": "text_or_structured_only",
                "rule_refs": ["R9.1"],
                "required_units": ["mm", "毫米"],
                "canonical_unit": "mm",
                "validation_regex": r"^\d+(?:\.\d+)?(?:\s*[*x×]\s*\d+(?:\.\d+)?)?\s*(?:mm|毫米)$",
            },
            "dimensions_cm": {
                "eval_bucket": "A4",
                "categories": ["箱包"],
                "evidence_policy": "text_or_structured_only",
                "rule_refs": ["R9.1"],
                "required_units": ["cm", "厘米", "mm", "毫米"],
                "canonical_unit": "cm",
                "validation_regex": r"^\d+(?:\.\d+)?(?:\s*[*x×]\s*\d+(?:\.\d+)?){0,2}\s*(?:cm|厘米|mm|毫米)$",
            },
        },
    }

    rules_list: list[dict[str, Any]] = [
        {
            "rule_id": "R2.2",
            "title": "Category Attribute Matrix",
            "params": {
                "attr_matrix": {
                    "箱包": {
                        "all": ["brand", "series", "bag_style", "color", "material", "dimensions_cm", "model_code"],
                        "image_allowed": ["bag_style", "color", "material"],
                    },
                    "腕表": {
                        "all": ["brand", "series", "functions", "dial_color", "case_diameter_mm", "model_code"],
                        "image_allowed": ["dial_color"],
                    },
                }
            },
        },
        {
            "rule_id": "R3.2",
            "title": "Placeholder values",
            "params": {
                "placeholders": ["无", "暂无", "其他", "其它", "未知", "none", "n/a", "-"],
            },
        },
        {
            "rule_id": "R9.1",
            "title": "Text Normalization",
            "params": {},
        },
    ]
    if include_r65:
        rules_list.append(
            {
                "rule_id": "R6.5",
                "title": "Brand logo marks and generic pattern words are not series",
                "params": {
                    "logo_marks": [
                        {"surface": "双V", "brand_scope": "brand_velmont"},
                        {"surface": "VV", "brand_scope": "brand_velmont"},
                        {"surface": "全局徽标", "brand_scope": None},
                    ],
                    "pattern_words": ["鱼鳞纹", "菱格花纹"],
                    "descriptor_words": ["经典", "金属", "装饰", "立体", "款", "扣", "满印", "标识", "标志"],
                },
            }
        )

    norm_rules_doc: dict[str, Any] = {
        "version": version,
        "normalization_algorithm": {
            "rule_id": "R9.1",
            "punct_map": {"×": "*", "＊": "*", "（": "(", "）": ")"},
            "trad_to_simp_map": {"雙": "双", "紋": "纹", "經": "经", "飾": "饰", "錶": "表"},
            "tm_sentinel": "U+E000",
            "test_vectors": [
                {"a": "  VV  Aurora  ", "b": "vv aurora", "expected_equal": True},
                {"a": "雙V", "b": "双v", "expected_equal": True},
            ],
        },
        "rules": rules_list,
    }

    (dest_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (dest_dir / "open_value_rules.json").write_text(
        json.dumps(open_rules_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (dest_dir / "normalization_and_rules.json").write_text(
        json.dumps(norm_rules_doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    files_manifest: dict[str, dict[str, str]] = {
        "concepts.json": {"sha256": _sha256_file(dest_dir / "concepts.json")},
        "open_value_rules.json": {"sha256": _sha256_file(dest_dir / "open_value_rules.json")},
        "normalization_and_rules.json": {"sha256": _sha256_file(dest_dir / "normalization_and_rules.json")},
    }

    if include_equivalence:
        eq_doc = {
            "version": version,
            "groups": [
                {
                    "group_id": "EQ_VELMONT_AURORA",
                    "attr": "series",
                    "brand_scope": "brand_velmont",
                    "primary_id": "series_velmont_aurora",
                    "member_ids": ["series_velmont_aurora", "series_velmont_aurora_alt"],
                }
            ],
        }
        (dest_dir / "equivalence.json").write_text(json.dumps(eq_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        files_manifest["equivalence.json"] = {"sha256": _sha256_file(dest_dir / "equivalence.json")}

    manifest_doc = {"version": version, "id_mappings": {}, "files": files_manifest}
    (dest_dir / "manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest_dir


def _make_fictional_v4_bundle(lexicon_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a production-faithful V4 bundle bound to our fictional lexicon and fictional dataset."""
    base_bundle = deepcopy(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    base_bundle["globalConfig"]["publicLexiconPath"] = str(lexicon_dir)

    # Keep 箱包, 腕表, and terminal branch with clean fictional attribute subsets matching our lexicon R2.2
    keep_cats = {"箱包", "腕表"}
    allowed_attrs_by_cat = {
        "箱包": {"brand", "series", "bag_style", "color", "material", "dimensions_cm", "model_code"},
        "腕表": {"brand", "series", "functions", "dial_color", "case_diameter_mm", "model_code"},
    }
    for ra in base_bundle.get("rootAttributes") or []:
        ra["imagePolicy"] = "never"
        ra.pop("imageConfig", None)
        rc = (ra.get("parseConfig") or {}).get("routeConfig")
        if isinstance(rc, dict):
            rc["targetCategories"] = ["箱包", "腕表"]
        if str(ra.get("code")) == "series":
            fb = (ra.setdefault("parseConfig", {})).get("fallbackScan")
            if isinstance(fb, dict):
                fb["minAsciiSeriesScanLen"] = 2
            ra["parseConfig"]["detectSeriesConflictWithText"] = True
    kept_branches = []
    for br in base_bundle.get("branches") or []:
        cname = str(br.get("routeCanonicalName") or br.get("name") or "")
        if not br.get("terminal") and cname not in keep_cats:
            continue
        if not br.get("terminal"):
            allowed = allowed_attrs_by_cat[cname]
            br["attributes"] = [a for a in (br.get("attributes") or []) if str(a.get("code")) in allowed]
            # Text-only synthetic fixtures + 2-char ASCII series scan for fictional "VV"
            for a in br["attributes"]:
                a["imagePolicy"] = "never"
                a.pop("imageConfig", None)
                if str(a.get("code")) == "series":
                    fb = (a.setdefault("parseConfig", {})).get("fallbackScan")
                    if isinstance(fb, dict):
                        fb["minAsciiSeriesScanLen"] = 2
                    a["parseConfig"]["detectSeriesConflictWithText"] = True
                if str(a.get("code")) == "functions":
                    a.setdefault("parseConfig", {})["knownAtomicTerms"] = []
        kept_branches.append(br)
    base_bundle["branches"] = kept_branches

    binding = {
        "datasetName": "fictional_dataset",
        "sourceType": "json_records",
        "fieldContracts": {
            "descriptiveTextFields": ["title", "name"],
            "labeledTextFields": [],
            "seriesFields": ["series_name", "series_other_name"],
            "structuredFields": ["category_name", "brand_name", "series_name", "series_other_name", "bag_style", "functions", "color", "dial_color"],
        },
        "allowedFields": [
            "category_name",
            "brand_name",
            "series_name",
            "series_other_name",
            "bag_style",
            "functions",
            "color",
            "dial_color",
            "title",
            "name",
        ],
    }
    base_bundle["bindings"] = [binding]
    return base_bundle, binding


def _write_fictional_nickname_manifest(path: Path, *, version: str = "3.0.9") -> Path:
    doc = {
        "version": version,
        "entries": [
            {
                "surface": "海鸥",
                "concept_id": "series_velmont_tide",
                "brand_scope": ["brand_velmont"],
                "brand_only": True,
                "kind": "nickname",
            },
            {
                "surface": "海鸥",
                "concept_id": "series_kestrel_tide",
                "brand_scope": ["brand_kestrel"],
                "brand_only": True,
                "kind": "nickname",
            },
            {
                "surface": "小篮子",
                "concept_id": "series_velmont_basket",
                "brand_scope": ["brand_velmont"],
                "brand_only": True,
                "kind": "nickname",
            },
            {
                "surface": "小篮子",
                "concept_id": "series_kestrel_basket",
                "brand_scope": ["brand_kestrel"],
                "brand_only": True,
                "kind": "nickname",
            },
            {
                "surface": "VV Aurora",
                "concept_id": "series_velmont_aurora",
                "brand_scope": ["brand_velmont"],
                "brand_only": False,
                "kind": "official",
            },
        ],
        "cross_attr_non_series_collisions": [
            {
                "surface": "小篮子",
                "non_series_attr": "bag_style",
                "non_series_concept_id": "bag_style_handbag",
            }
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _chat_ok_json(obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "chatcmpl-pointfix-test",
        "object": "chat.completion",
        "model": "fake-9b",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 12, "total_tokens": 24},
    }


def _make_mock_model_client(handler: Any | None = None) -> ModelClient:
    """Create an offline ModelClient backed by httpx.MockTransport (zero GPU / zero network)."""
    settings = {
        **DEFAULT_MODEL_SETTINGS,
        "engineMode": "v4",
        "defaultModel": {
            **DEFAULT_MODEL_SETTINGS["defaultModel"],
            "baseUrl": "http://mock.offline.local/v1",
            "model": "WeMM-Ecom-9B-FP8",
        },
        "advancedModel": {
            **DEFAULT_MODEL_SETTINGS["advancedModel"],
            "enabled": False,
            "baseUrl": "http://mock.offline.local/v1",
            "model": "Qwen3-VL-4B-Instruct-FP8",
            "enableThinking": False,
        },
    }

    def _default_missing(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        props = (((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        resp: dict[str, Any] = {}
        for k, spec in props.items():
            sub_props = (spec.get("properties") or {}) if isinstance(spec, dict) else {}
            if "values" in sub_props:
                resp[k] = {"values": [], "span": "", "source_field": ""}
            else:
                resp[k] = {"value": "MISSING", "span": "", "source_field": ""}
        return httpx.Response(200, json=_chat_ok_json(resp))

    return ModelClient(settings=settings, transport=httpx.MockTransport(handler or _default_missing))


# ------------------------------------------------------------------------------
# Task 1: End-to-End Group Index Export Contract Test against real attr_eval
# ------------------------------------------------------------------------------


def test_task1_group_index_export_passes_attr_eval_a12_a6_a7_a10(tmp_path: Path) -> None:
    """E2E: fictional engine run -> export predictions & group-index -> score A12/A6/A7/A10 via read-only tools.attr_eval."""
    lex_dir = _write_fictional_lexicon(tmp_path / "vocab_309", version="3.0.9")
    nick_path = _write_fictional_nickname_manifest(tmp_path / "nickname_surfaces_3.0.9.json", version="3.0.9")

    approved_decisions = [
        {
            "ruleId": "rule_style_basket",
            "attrCode": "bag_style",
            "surface": "小篮子",
            "ruleKind": "nickname",
            "brandScope": "",
            "targetConceptId": "bag_style_handbag",
            "applicableCategories": ["箱包"],
        }
    ]
    declared_groups = [
        {"attrCode": "color", "conceptId": "color_black"},  # 0-hit declared group for A10 verification
    ]

    bundle, binding = _make_fictional_v4_bundle(lex_dir)
    compiled = compile_v4_bundle(bundle)

    rel_path = tmp_path / "m2_release_309.json"
    frozen_doc, rel = build_m2_candidate_release(
        release_id="rel_e2e_309_v1",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        nickname_surfaces_path=nick_path,
        approved_decisions=approved_decisions,
        declared_groups=declared_groups,
        out_path=rel_path,
        profile=compiled,
    )
    assert frozen_doc["buildSummary"]["lexiconVersion"] == "3.0.9"
    assert frozen_doc["buildSummary"]["r65RuleSha256"] == rel.lexicon.r65_rule_sha256

    raw_records: list[dict[str, Any]] = [
        {
            "record_id": "rec_00000001",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "腕表", "brand_name": "Velmont", "title": "Velmont 海鸥 自动机械腕表"},
        },
        {
            "record_id": "rec_00000002",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "腕表", "brand_name": "Kestrel", "title": "Kestrel 海鸥 潜航腕表"},
        },
        {
            "record_id": "rec_00000003",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "腕表", "brand_name": "Solara", "title": "Solara 海鸥 经典腕表"},
        },
        {
            "record_id": "rec_00000004",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 小篮子 皮革女包"},
        },
        {
            "record_id": "rec_00000005",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Kestrel", "title": "Kestrel 小篮子 日常女包"},
        },
        {
            "record_id": "rec_00000006",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "series_name": "VV Aurora", "title": "Velmont VV Aurora 手提包"},
        },
        {
            "record_id": "rec_00000007",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "series_name": "极光老款", "title": "Velmont 极光老款 手提包"},
        },
        {
            "record_id": "rec_00000008",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "腕表",
                "brand_name": "Velmont",
                "series_name": "VV Aurora",
                "functions": ["日期显示", "计时", "神秘星象仪"],
                "title": "Velmont VV Aurora 多功能腕表",
            },
        },
        {
            "record_id": "rec_00000009",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "未知星云系列",
                "title": "Velmont 未知星云系列 手提包",
            },
        },
        {
            "record_id": "rec_0000000a",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "双V",
                "title": "Velmont 经典双V金属装饰 手提包",
            },
        },
    ]

    store = ProductIntelStore(tmp_path / "store")
    profile_rec, compiled_store = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    pid = str(profile_rec["id"])

    async def _run_e2e() -> dict[str, Any]:
        mc = _make_mock_model_client()
        try:
            return await run_batch_v4(
                compiled=compiled_store,
                records=raw_records,
                model_client=mc,
                store=store,
                m2_release=rel,
                allow_visual_routing=False,
                persist_result=True,
                seed_declared_groups=True,
                concurrency=2,
            )
        finally:
            await mc.aclose()

    batch_out = asyncio.run(_run_e2e())
    results = batch_out["items"]
    assert len(results) == len(raw_records)

    pred_path = tmp_path / "predictions.jsonl"
    gi_path = tmp_path / "group_index.json"
    exported_preds = export_v4_predictions_jsonl(
        results,
        pred_path,
        expected_record_ids=[r["record_id"] for r in raw_records],
    )
    gi_raw = export_v4_group_index_from_sqlite(
        store.db_path,
        profile_id=pid,
        out_json_path=gi_path,
        lexicon=rel.lexicon,
    )
    store.close()

    # 1. Verify flat group-index contract fields strictly
    assert gi_raw["release"]["release_id"] == "rel_e2e_309_v1"
    assert gi_raw["release"]["vocab_version"] == "3.0.9"
    assert gi_raw["release"]["r6_5_rule_sha256"] == rel.lexicon.r65_rule_sha256
    assert gi_raw["item_count"] == len(raw_records)
    assert gi_raw["membership_count"] == len(gi_raw["memberships"])

    catalog_by_gid = {g["group_id"]: g for g in gi_raw["groups"]}
    assert len(catalog_by_gid) == len(gi_raw["groups"])
    for g in gi_raw["groups"]:
        assert g["release_id"] == "rel_e2e_309_v1"
        assert g["group_id"] == g["group_code"]
        if g["attr_code"] == "category" and g["status"] == "active":
            assert g["target_concept_id"] in ("cat_bag", "cat_watch", "cat_non_target")
        if g["value_type"] in ("pending_raw", "pending_oov"):
            assert g["status"] == "pending"

    # Verify OOV pending groups exist and are strictly status=pending
    pending_groups = [g for g in gi_raw["groups"] if g["status"] == "pending"]
    pending_names = {g["canonical_name"] for g in pending_groups}
    assert "未知星云系列" in pending_names
    assert "神秘星象仪" in pending_names
    # Verify R6.5 logo mark "双V" did NOT become a pending or active group
    assert not any(
        g["attr_code"] == "series" and g["canonical_name"] in ("双V", "VV") and "brand_velmont" in g["scope_key"]
        for g in gi_raw["groups"]
    )
    assert not any(g.get("target_concept_id") == "series_velmont_vv_retired" for g in gi_raw["groups"])

    # Verify flat memberships shape
    for m in gi_raw["memberships"]:
        for req_k in ("record_id", "item_key", "attr_code", "group_id", "group_code", "scope_key", "status", "release_id"):
            assert req_k in m
        assert m["group_id"] == m["group_code"]
        assert m["group_id"] in catalog_by_gid
        assert m["release_id"] == "rel_e2e_309_v1"
        if m["attr_code"] == "functions":
            assert "atom_index" in m
            assert "surface" in m
        else:
            assert "atom_index" not in m
            assert "surface" not in m

    # Multi-value rec_0008 should have 2 active atoms (日期显示, 计时) + 1 pending atom (神秘星象仪)
    rec8_fn_mems = [m for m in gi_raw["memberships"] if m["record_id"] == "rec_00000008" and m["attr_code"] == "functions"]
    assert len(rec8_fn_mems) == 3
    assert sum(1 for m in rec8_fn_mems if m["status"] == "active") == 2
    assert sum(1 for m in rec8_fn_mems if m["status"] == "pending" and m["surface"] == "神秘星象仪") == 1

    # Scalar OOV rec_0009 & R6.5 rec_0010 must NOT leak pending group into predictions.jsonl
    pred_by_rid = {p["record_id"]: p for p in exported_preds}
    assert pred_by_rid["rec_00000009"]["attributes"]["series"] == "MISSING"
    assert pred_by_rid["rec_00000009"]["groups"].get("series") is None
    assert pred_by_rid["rec_0000000a"]["attributes"]["series"] == "MISSING"
    assert pred_by_rid["rec_0000000a"]["groups"].get("series") is None

    # Equivalence-folded pair rec_0006 & rec_0007 share identical group_id
    assert pred_by_rid["rec_00000006"]["groups"]["series"] == pred_by_rid["rec_00000007"]["groups"]["series"]

    # Every active group_id in predictions.jsonl must exist in catalog_by_gid (zero dangling IDs)
    for p in exported_preds:
        for _ac, gv in (p.get("groups") or {}).items():
            if isinstance(gv, str):
                assert gv in catalog_by_gid
                assert catalog_by_gid[gv]["status"] == "active"
            elif isinstance(gv, list):
                for elem in gv:
                    if isinstance(elem, str):
                        assert elem in catalog_by_gid
                        assert catalog_by_gid[elem]["status"] == "active"

    # 2. Invoke read-only tools.attr_eval scorer directly for A12, A6, A7, A10!
    eval_lex = load_lexicon(lex_dir, verify_sha256=True)
    eval_eq = load_equivalence_table(lex_dir / "equivalence.json", lexicon=eval_lex)
    eval_preds = load_predictions_jsonl(pred_path, lexicon=eval_lex)
    eval_gi = parse_group_index(gi_raw)

    a12_cases_raw = {
        "schema_version": "a12-cases-v1",
        "expected_release": {
            "release_id": "rel_e2e_309_v1",
            "vocab_version": "3.0.9",
            "manifest_sha256": rel.lexicon_manifest_sha256,
            "equivalence_sha256": rel.equivalence_table_sha256,
        },
        "min_comparable_pairs": 2,
        "cases": [
            {
                "case_id": "c_tide_v",
                "record_id": "rec_00000001",
                "normalized_nickname": "海鸥",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_velmont",
                "expected_concept_id": "series_velmont_tide",
            },
            {
                "case_id": "c_tide_k",
                "record_id": "rec_00000002",
                "normalized_nickname": "海鸥",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_kestrel",
                "expected_concept_id": "series_kestrel_tide",
            },
            {
                "case_id": "c_tide_neg",
                "record_id": "rec_00000003",
                "normalized_nickname": "海鸥",
                "target_attr": "series",
                "polarity": "negative",
                "brand_concept_id": "brand_solara",
                "expected_concept_id": None,
            },
            {
                "case_id": "c_basket_v_series",
                "record_id": "rec_00000004",
                "normalized_nickname": "小篮子",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_velmont",
                "expected_concept_id": "series_velmont_basket",
            },
            {
                "case_id": "c_basket_v_style",
                "record_id": "rec_00000004",
                "normalized_nickname": "小篮子",
                "target_attr": "bag_style",
                "polarity": "positive",
                "brand_concept_id": "brand_velmont",
                "expected_concept_id": "bag_style_handbag",
            },
            {
                "case_id": "c_basket_k_series",
                "record_id": "rec_00000005",
                "normalized_nickname": "小篮子",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_kestrel",
                "expected_concept_id": "series_kestrel_basket",
            },
            {
                "case_id": "c_basket_k_style",
                "record_id": "rec_00000005",
                "normalized_nickname": "小篮子",
                "target_attr": "bag_style",
                "polarity": "positive",
                "brand_concept_id": "brand_kestrel",
                "expected_concept_id": "bag_style_handbag",
            },
        ],
        "comparable_pairs": [
            {
                "pair_id": "pair_tide",
                "normalized_nickname": "海鸥",
                "target_attr": "series",
                "case_id_a": "c_tide_v",
                "case_id_b": "c_tide_k",
            },
            {
                "pair_id": "pair_basket_series",
                "normalized_nickname": "小篮子",
                "target_attr": "series",
                "case_id_a": "c_basket_v_series",
                "case_id_b": "c_basket_k_series",
            },
        ],
    }
    a12_cases = parse_a12_cases(a12_cases_raw, lexicon=eval_lex)
    res_a12 = score_a12(a12_cases, eval_preds, eval_gi, eval_lex, equivalence=eval_eq)
    assert res_a12["material_valid"] is True, res_a12
    assert res_a12["material_errors"] == []
    assert res_a12["status"] == "pass", res_a12
    assert res_a12["passed"] is True

    # Score A6 & A7 on gold records
    def _ev(frag: str) -> list[dict[str, Any]]:
        return [{"source_type": "text", "json_pointer": "/title", "verbatim_fragment": frag, "occurrence_index": 0}]

    gold_raw = [
        {
            "schema_version": "3.0.0",
            "record_id": "rec_00000001",
            "dataset_name": "xbiao_watch_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_watch", "text_evidences": _ev("腕表"), "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_velmont", "text_evidences": _ev("Velmont"), "image_evidences": []},
                "series": {"status": "ok", "concept_id": "series_velmont_tide", "text_evidences": _ev("海鸥"), "image_evidences": []},
            },
        },
        {
            "schema_version": "3.0.0",
            "record_id": "rec_00000002",
            "dataset_name": "xbiao_watch_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_watch", "text_evidences": _ev("腕表"), "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_kestrel", "text_evidences": _ev("Kestrel"), "image_evidences": []},
                "series": {"status": "ok", "concept_id": "series_kestrel_tide", "text_evidences": _ev("海鸥"), "image_evidences": []},
            },
        },
        {
            "schema_version": "3.0.0",
            "record_id": "rec_00000006",
            "dataset_name": "std_sku_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_bag", "text_evidences": _ev("箱包"), "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_velmont", "text_evidences": _ev("Velmont"), "image_evidences": []},
                "series": {"status": "ok", "concept_id": "series_velmont_aurora", "text_evidences": _ev("VV Aurora"), "image_evidences": []},
                "bag_style": {"status": "ok", "concept_id": "bag_style_handbag", "text_evidences": _ev("手提包"), "image_evidences": []},
            },
        },
        {
            "schema_version": "3.0.0",
            "record_id": "rec_00000007",
            "dataset_name": "std_sku_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_bag", "text_evidences": _ev("箱包"), "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_velmont", "text_evidences": _ev("Velmont"), "image_evidences": []},
                "series": {"status": "ok", "concept_id": "series_velmont_aurora_alt", "text_evidences": _ev("极光老款"), "image_evidences": []},
                "bag_style": {"status": "ok", "concept_id": "bag_style_handbag", "text_evidences": _ev("手提包"), "image_evidences": []},
            },
        },
    ]
    gold_path = tmp_path / "gold.jsonl"
    gold_path.write_text("\n".join(json.dumps(g, ensure_ascii=False) for g in gold_raw) + "\n", encoding="utf-8")
    gold_records = load_gold_jsonl(gold_path, lexicon=eval_lex)
    res_a6, res_a7 = score_a6_a7(gold_records, eval_preds, eval_lex, equivalence=eval_eq)
    assert res_a6["status"] == "pass", res_a6
    assert res_a6["wrong_merge_groups"] == 0
    assert res_a7["status"] == "pass", res_a7

    # Score A10 on SQLite ledger
    ledger_snap = export_ledger_snapshot_from_sqlite(tmp_path / "store" / "product_intel.db", profile_id=pid)
    res_a10 = score_a10(ledger_snap)
    assert res_a10["status"] == "pass", res_a10
    assert res_a10["drift_groups"] == 0
    assert res_a10["material_conflict_groups"] == 0
    assert res_a10["zero_zero_groups"] >= 1


def test_task1_legacy_db_category_target_concept_backfill_on_export(tmp_path: Path) -> None:
    """Even on a pre-existing DB whose category route group had NULL target_concept_id, export backfills it cleanly."""
    lex_dir = _write_fictional_lexicon(tmp_path / "vocab_309", version="3.0.9")
    bundle, _binding = _make_fictional_v4_bundle(lex_dir)

    store = ProductIntelStore(tmp_path / "store_leg")
    prof_rec, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    pid = str(prof_rec["id"])
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_legacy_cat")

    with closing(sqlite3.connect(str(store.db_path))) as conn:
        conn.execute(
            "UPDATE pi_attr_groups SET target_concept_id = NULL WHERE profile_id = ? AND attr_code = 'category'",
            (pid,),
        )
        conn.commit()

    gi = export_v4_group_index_from_sqlite(store.db_path, profile_id=pid, lexicon=rel.lexicon)
    store.close()
    cat_groups = [g for g in gi["groups"] if g["attr_code"] == "category" and g["canonical_name"] in ("箱包", "腕表")]
    assert len(cat_groups) == 2
    assert {g["target_concept_id"] for g in cat_groups} == {"cat_bag", "cat_watch"}


# ------------------------------------------------------------------------------
# Task 2: R6.5 Brand Logo Marks & Pattern Words + 3.0.9 retired_concepts
# ------------------------------------------------------------------------------


def test_task2_r65_all_required_scenarios_m1_direct_and_m2_upgrade(tmp_path: Path) -> None:
    """Verify all 8 R6.5 + retired_concepts requirements in BOTH M1-direct (3.0.9) and M1(3.0.8)->M2(3.0.9) paths."""
    lex_309_dir = _write_fictional_lexicon(
        tmp_path / "vocab_309",
        version="3.0.9",
        include_r65=True,
        retire_velmont_vv=True,
        remove_pattern_synonym=True,
    )
    lex_308_dir = _write_fictional_lexicon(
        tmp_path / "vocab_308",
        version="3.0.8",
        include_r65=False,
        retire_velmont_vv=False,
        remove_pattern_synonym=False,
    )

    lex_309 = V4PublicLexicon(lex_309_dir, verify_sha256=True)
    lex_308 = V4PublicLexicon(lex_308_dir, verify_sha256=True)

    # 7a. Retired concept is treated as non-existent in 3.0.9 lexicon & vocab export
    assert lex_309.has_r65 is True
    assert lex_309.r65_rule_sha256 is not None and len(lex_309.r65_rule_sha256) == 64
    assert "series_velmont_vv_retired" in lex_309.retired_concept_ids
    assert "series_velmont_vv_retired" not in lex_309.concepts
    assert not lex_309.lookup("series", "双V", category="箱包", brand_concept_id="brand_velmont").matched
    assert not any(g.get("targetConceptId") == "series_velmont_vv_retired" for g in lex_309.export_vocab_groups())

    # 8a. Old 3.0.8 lexicon (no R6.5) has identical legacy behavior
    assert lex_308.has_r65 is False
    assert lex_308.r65_rule_sha256 is None
    assert lex_308.retired_concept_ids == frozenset()
    lk_308 = lex_308.lookup("series", "双V", category="箱包", brand_concept_id="brand_velmont")
    assert lk_308.matched and lk_308.concept_id == "series_velmont_vv_retired"
    assert lex_308.is_r65_non_series("双V", brand_concept_id="brand_velmont") == (False, "")

    # Retired concept rejections in M2 release compiler (equivalence, approvedRules, declaredGroups, brandOnlySurfaces)
    with pytest.raises(V4M2ReleaseError, match="retired"):
        compile_m2_release(
            {
                "releaseId": "bad_eq",
                "equivalenceTable": {"series_velmont_vv_retired": "series_velmont_aurora"},
                "approvedRules": [],
            },
            lexicon=lex_309,
        )
    with pytest.raises(V4M2ReleaseError, match="retired"):
        compile_m2_release(
            {
                "releaseId": "bad_rule",
                "approvedRules": [
                    {
                        "ruleId": "r1",
                        "attrCode": "series",
                        "surface": "双V",
                        "brandScope": "brand_velmont",
                        "targetConceptId": "series_velmont_vv_retired",
                    }
                ],
            },
            lexicon=lex_309,
        )
    with pytest.raises(V4M2ReleaseError, match="retired"):
        compile_m2_release(
            {
                "releaseId": "bad_decl",
                "approvedRules": [],
                "declaredGroups": [{"attrCode": "series", "conceptId": "series_velmont_vv_retired"}],
            },
            lexicon=lex_309,
        )
    with pytest.raises(V4M2ReleaseError, match="retired"):
        compile_m2_release(
            {
                "releaseId": "bad_bo",
                "approvedRules": [],
                "brandOnlySurfaces": [
                    {
                        "attrCode": "series",
                        "surface": "双V",
                        "brandScope": "brand_velmont",
                        "targetConceptId": "series_velmont_vv_retired",
                    }
                ],
            },
            lexicon=lex_309,
        )

    bundle_309, binding = _make_fictional_v4_bundle(lex_309_dir)
    bundle_308, _ = _make_fictional_v4_bundle(lex_308_dir)
    compiled_309 = compile_v4_bundle(bundle_309)
    compiled_308 = compile_v4_bundle(bundle_308)
    rel_309 = build_base_m2_release_from_lexicon(lex_309, profile=compiled_309, release_id="rel_r65_309")
    rel_308 = build_base_m2_release_from_lexicon(lex_308, profile=compiled_308, release_id="rel_old_308")

    cases: list[dict[str, Any]] = [
        # 1. Standalone logo mark in title -> MISSING
        {
            "record_id": "r65_1_logo_title",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 双V 手提包"},
        },
        # 1b. Standalone global logo mark (brand_scope=null) -> MISSING on any brand
        {
            "record_id": "r65_1b_global_logo",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Kestrel", "series_name": "全局徽标", "title": "Kestrel 全局徽标 手提包"},
        },
        # 2. Logo mark + descriptor words -> MISSING
        {
            "record_id": "r65_2_logo_desc",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "经典双V金属装饰",
                "title": "Velmont 经典双V金属装饰 手提包",
            },
        },
        {
            "record_id": "r65_2b_latin_logo_desc",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "Velmont 立体VV款",
                "title": "Velmont 立体VV款 手提包",
            },
        },
        # 3. Pattern word -> MISSING (both bare & with descriptor)
        {
            "record_id": "r65_3_pattern",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "满印鱼鳞纹",
                "title": "Velmont 满印鱼鳞纹 手提包",
            },
        },
        # 4. Structured series field only has logo mark, title has formal series -> takes formal series VV Aurora
        {
            "record_id": "r65_4_struct_logo_title_formal",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "双V",
                "title": "Velmont VV Aurora 皮革手提包",
            },
        },
        # 4b. Structured series field has logo mark while title has completely unrelated formal series ("Velmont Basket")
        #     -> triggers unverifiable conflict in 3.0.8, cleanly resolved to formal series Velmont Basket under 3.0.9!
        {
            "record_id": "r65_4b_struct_logo_conflict_formal",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "双V",
                "title": "Velmont Basket 皮革手提包",
            },
        },
        # 5. Formal series "VV Aurora" matches as normal (whole-word comparison only)
        {
            "record_id": "r65_5_formal_vv_aurora",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "title": "Velmont VV Aurora 手提包",
            },
        },
        # 6. Cross-brand same surface ("双V" / "VV" under Kestrel) unaffected by Velmont's logo_mark
        {
            "record_id": "r65_6_cross_brand_cjk",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Kestrel",
                "series_name": "双V",
                "title": "Kestrel 双V 手提包",
            },
        },
        {
            "record_id": "r65_6b_cross_brand_latin",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Kestrel",
                "title": "Kestrel VV 手提包",
            },
        },
        # Bonus: removed pattern synonym ("波点花纹" was synonym of VV Aurora in 3.0.8, removed in 3.0.9)
        {
            "record_id": "r65_removed_syn",
            "dataset_name": "fictional_dataset",
            "item": {
                "category_name": "箱包",
                "brand_name": "Velmont",
                "series_name": "波点花纹",
                "title": "Velmont 波点花纹 手提包",
            },
        },
    ]

    async def _run_batch_mock(comp: Any, release: Any) -> list[dict[str, Any]]:
        mc = _make_mock_model_client()
        try:
            out = await run_batch_v4(
                compiled=comp,
                records=cases,
                model_client=mc,
                m2_release=release,
                allow_visual_routing=False,
                persist_result=False,
                concurrency=2,
            )
            return out["items"]
        finally:
            await mc.aclose()

    # --- Path A: M1 directly on 3.0.9 + M2 on 3.0.9 ---
    res_309 = asyncio.run(_run_batch_mock(compiled_309, rel_309))
    by_rid_309 = {r["recordId"]: r for r in res_309}

    for miss_rid in ("r65_1_logo_title", "r65_1b_global_logo", "r65_2_logo_desc", "r65_2b_latin_logo_desc", "r65_3_pattern"):
        r = by_rid_309[miss_rid]
        assert r["attributes"]["series"]["status"] == "missing", (miss_rid, r["attributes"]["series"])
        assert "series" not in (r.get("groups") or {}), (miss_rid, r.get("groups"))
        assert not [ev for ev in (r.get("oovEvidences") or []) if ev.get("attrCode") == "series"], (miss_rid, r.get("oovEvidences"))

    assert by_rid_309["r65_4_struct_logo_title_formal"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_309["r65_4_struct_logo_title_formal"]["attributes"]["series"]["value"] == "VV Aurora"
    assert by_rid_309["r65_4_struct_logo_title_formal"]["groups"]["series"]["targetConceptId"] == "series_velmont_aurora"
    assert by_rid_309["r65_4b_struct_logo_conflict_formal"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_309["r65_4b_struct_logo_conflict_formal"]["attributes"]["series"]["value"] == "Velmont Basket"
    assert by_rid_309["r65_4b_struct_logo_conflict_formal"]["groups"]["series"]["targetConceptId"] == "series_velmont_basket"

    assert by_rid_309["r65_5_formal_vv_aurora"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_309["r65_5_formal_vv_aurora"]["attributes"]["series"]["value"] == "VV Aurora"
    assert by_rid_309["r65_5_formal_vv_aurora"]["groups"]["series"]["targetConceptId"] == "series_velmont_aurora"

    assert by_rid_309["r65_6_cross_brand_cjk"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_309["r65_6_cross_brand_cjk"]["groups"]["series"]["targetConceptId"] == "series_kestrel_vv"
    assert by_rid_309["r65_6b_cross_brand_latin"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_309["r65_6b_cross_brand_latin"]["groups"]["series"]["targetConceptId"] == "series_kestrel_vv"

    # --- Path B: M1 on old 3.0.8 (no R6.5) -> M2 on 3.0.9 (the replay upgrade path!) ---
    res_m1_308_only = asyncio.run(_run_batch_mock(compiled_308, rel_308))
    by_rid_308 = {r["recordId"]: r for r in res_m1_308_only}
    # Confirm old 3.0.8 behavior is unchanged: 双V matched retired concept & 波点花纹 matched VV Aurora!
    assert by_rid_308["r65_1_logo_title"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_308["r65_1_logo_title"]["groups"]["series"]["targetConceptId"] == "series_velmont_vv_retired"
    assert by_rid_308["r65_removed_syn"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_308["r65_removed_syn"]["groups"]["series"]["targetConceptId"] == "series_velmont_aurora"
    # In 3.0.8, structured "双V" vs title non-overlapping synonym "极光" produced an unverifiable conflict!
    assert by_rid_308["r65_4b_struct_logo_conflict_formal"]["attributes"]["series"]["status"] == "unverifiable"

    # Now apply 3.0.9 M2 release on top of the exact 3.0.8 M1 results (pure CPU, no LLM!)
    store_upg = ProductIntelStore(tmp_path / "store_upg")
    prof_upg, _ = import_v4_bundle_to_store(store_upg, bundle_309, import_vocab=False)
    pid_upg = str(prof_upg["id"])

    upgraded_items: list[dict[str, Any]] = []
    commit_payload: list[dict[str, Any]] = []
    for rec, m1_res in zip(cases, res_m1_308_only):
        ft = {k: str(v) for k, v in rec["item"].items() if v is not None}
        upg = apply_v4_m2_grouping(
            compiled=compiled_308,
            m2_release=rel_309,
            item_result=m1_res,
            field_texts=ft,
            binding=binding,
        )
        upgraded_items.append(upg)
        commit_payload.append(
            {
                "item_key": f"fictional_dataset:{rec['record_id']}",
                "result": upg,
                "field_texts": ft,
            }
        )

    commit_v4_chunk(store_upg, profile_id=pid_upg, profile_version=1, items=commit_payload, m2_release=rel_309)
    gi_upg = export_v4_group_index_from_sqlite(store_upg.db_path, profile_id=pid_upg, lexicon=lex_309)
    store_upg.close()

    by_rid_upg = {r["recordId"]: r for r in upgraded_items}
    for miss_rid in (
        "r65_1_logo_title",
        "r65_1b_global_logo",
        "r65_2_logo_desc",
        "r65_2b_latin_logo_desc",
        "r65_3_pattern",
        "r65_removed_syn",
    ):
        r = by_rid_upg[miss_rid]
        assert r["attributes"]["series"]["status"] == "missing", (miss_rid, r["attributes"]["series"])
        assert "series" not in (r.get("groups") or {}), (miss_rid, r.get("groups"))
        assert not [ev for ev in (r.get("oovEvidences") or []) if ev.get("attrCode") == "series"]

    # False conflict (structured "双V" vs title "VV Aurora" / "极光") resolved cleanly to formal series "VV Aurora"!
    assert by_rid_upg["r65_4_struct_logo_title_formal"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_upg["r65_4_struct_logo_title_formal"]["attributes"]["series"]["value"] == "VV Aurora"
    assert by_rid_upg["r65_4_struct_logo_title_formal"]["groups"]["series"]["targetConceptId"] == "series_velmont_aurora"
    assert by_rid_upg["r65_4b_struct_logo_conflict_formal"]["attributes"]["series"]["status"] == "ok"
    assert by_rid_upg["r65_4b_struct_logo_conflict_formal"]["attributes"]["series"]["value"] == "Velmont Basket"
    assert by_rid_upg["r65_4b_struct_logo_conflict_formal"]["groups"]["series"]["targetConceptId"] == "series_velmont_basket"

    assert by_rid_upg["r65_5_formal_vv_aurora"]["groups"]["series"]["targetConceptId"] == "series_velmont_aurora"
    assert by_rid_upg["r65_6_cross_brand_cjk"]["groups"]["series"]["targetConceptId"] == "series_kestrel_vv"
    assert by_rid_upg["r65_6b_cross_brand_latin"]["groups"]["series"]["targetConceptId"] == "series_kestrel_vv"

    # Retired concept ID NEVER appears in any exported group!
    assert not any(g.get("target_concept_id") == "series_velmont_vv_retired" for g in gi_upg["groups"])


def test_task2_r65_filters_llm_output_without_creating_oov(tmp_path: Path) -> None:
    """When 9B outputs a brand logo mark or pattern word as series, R6.5 discards it to MISSING with zero OOV."""
    lex_309_dir = _write_fictional_lexicon(tmp_path / "vocab_309", version="3.0.9")
    bundle_309, binding = _make_fictional_v4_bundle(lex_309_dir)
    compiled = compile_v4_bundle(bundle_309)
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_llm_r65")

    def _llm_r65_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_content = ""
        for m in body.get("messages") or []:
            if m.get("role") == "user":
                user_content = str(m.get("content") or "")
        props = (((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        resp: dict[str, Any] = {}
        for k in props:
            if k == "series":
                if "鱼鳞纹" in user_content:
                    resp[k] = {"value": "鱼鳞纹", "span": "鱼鳞纹", "source_field": "title"}
                else:
                    resp[k] = {"value": "经典双V金属装饰", "span": "经典双V金属装饰", "source_field": "title"}
            elif k == "bag_style":
                resp[k] = {"value": "手提包", "span": "手提包", "source_field": "title"}
            else:
                resp[k] = {"value": "MISSING", "span": "", "source_field": ""}
        return httpx.Response(200, json=_chat_ok_json(resp))

    recs = [
        {
            "record_id": "llm_r65_1",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 经典双V金属装饰 手提包"},
        },
        {
            "record_id": "llm_r65_2",
            "dataset_name": "fictional_dataset",
            "item": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 鱼鳞纹 手提包"},
        },
    ]

    async def _run_llm_r65() -> list[dict[str, Any]]:
        mc = _make_mock_model_client(_llm_r65_handler)
        try:
            res = await run_batch_v4(
                compiled=compiled,
                records=recs,
                model_client=mc,
                m2_release=rel,
                allow_visual_routing=False,
                persist_result=False,
                concurrency=1,
            )
            return res["items"]
        finally:
            await mc.aclose()

    out = asyncio.run(_run_llm_r65())
    for r in out:
        assert r["attributes"]["series"]["status"] == "missing", r["attributes"]["series"]
        assert "series" not in (r.get("groups") or {})
        assert not [ev for ev in (r.get("oovEvidences") or []) if ev.get("attrCode") == "series"]


def test_task2_replay_bundle_v2_request_immutability_and_parity(tmp_path: Path) -> None:
    """Record a real replay-bundle-v2 SQLite with 3.0.8, replay cleanly with 3.0.8 (100% parity) AND with 3.0.9 release."""
    lex_308_dir = _write_fictional_lexicon(
        tmp_path / "vocab_308",
        version="3.0.8",
        include_r65=False,
        retire_velmont_vv=False,
        remove_pattern_synonym=False,
    )
    lex_309_dir = _write_fictional_lexicon(
        tmp_path / "vocab_309",
        version="3.0.9",
        include_r65=True,
        retire_velmont_vv=True,
        remove_pattern_synonym=True,
    )
    bundle_308, _ = _make_fictional_v4_bundle(lex_308_dir)
    bundle_309, _ = _make_fictional_v4_bundle(lex_309_dir)
    compiled_308 = compile_v4_bundle(bundle_308)
    compiled_309 = compile_v4_bundle(bundle_309)

    rel_308_path = tmp_path / "rel_308.json"
    rel_309_path = tmp_path / "rel_309.json"
    build_m2_candidate_release(
        release_id="rel_rep_308",
        lexicon_dir=lex_308_dir,
        equivalence_path=lex_308_dir / "equivalence.json",
        out_path=rel_308_path,
        profile=compiled_308,
    )
    build_m2_candidate_release(
        release_id="rel_rep_309",
        lexicon_dir=lex_309_dir,
        equivalence_path=lex_309_dir / "equivalence.json",
        out_path=rel_309_path,
        profile=compiled_309,
    )

    records = [
        {
            "id": "rep_1",
            "datasetName": "fictional_dataset",
            "payload": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 经典双V金属装饰 手提包"},
        },
        {
            "id": "rep_2",
            "datasetName": "fictional_dataset",
            "payload": {"category_name": "箱包", "brand_name": "Velmont", "series_name": "双V", "title": "Velmont VV Aurora 手提包"},
        },
        {
            "id": "rep_3",
            "datasetName": "fictional_dataset",
            "payload": {"category_name": "箱包", "brand_name": "Velmont", "title": "Velmont 鱼鳞纹 手提包"},
        },
        {
            "id": "rep_4",
            "datasetName": "fictional_dataset",
            "payload": {"category_name": "箱包", "brand_name": "Kestrel", "title": "Kestrel 双V 手提包"},
        },
    ]

    llm_calls_recorded = 0

    def _llm_handler(req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls_recorded
        llm_calls_recorded += 1
        body = json.loads(req.content.decode("utf-8"))
        user_msg = ""
        for m in body.get("messages") or []:
            if m.get("role") == "user":
                user_msg = str(m.get("content") or "")
        props = (((body.get("response_format") or {}).get("json_schema") or {}).get("schema") or {}).get("properties") or {}
        resp: dict[str, Any] = {}
        for k in props:
            if k == "series":
                if "VV Aurora" in user_msg:
                    resp[k] = {"value": "VV Aurora", "span": "VV Aurora", "source_field": "title"}
                elif "双V" in user_msg:
                    resp[k] = {"value": "双V", "span": "双V", "source_field": "title"}
                elif "鱼鳞纹" in user_msg:
                    resp[k] = {"value": "鱼鳞纹", "span": "鱼鳞纹", "source_field": "title"}
                else:
                    resp[k] = {"value": "MISSING", "span": "", "source_field": ""}
            elif k == "bag_style" and "手提包" in user_msg:
                resp[k] = {"value": "手提包", "span": "手提包", "source_field": "title"}
            else:
                resp[k] = {"value": "MISSING", "span": "", "source_field": ""}
        return httpx.Response(200, json=_chat_ok_json(resp))

    replay_db = tmp_path / "replay_v2.sqlite"
    pred_rec = tmp_path / "pred_rec.jsonl"
    rec_report = asyncio.run(
        run_offline_eval_v4(
            records=records,
            mode="record",
            profile_bundle=bundle_308,
            m2_release_path=rel_308_path,
            record_db_path=replay_db,
            replay_format="v2",
            work_dir=tmp_path / "work_rec",
            include_images=False,
            use_secondary=False,
            export_predictions_path=pred_rec,
            transport=httpx.MockTransport(_llm_handler),
        )
    )
    assert rec_report["summary"]["failedRecords"] == 0
    assert llm_calls_recorded > 0

    # 1. Cold offline replay with 3.0.8 (no transport -> zero network calls!) -> 100% parity
    pred_rep_308 = tmp_path / "pred_rep_308.jsonl"
    rep_308_report = asyncio.run(
        run_offline_eval_v4(
            records=None,
            mode="replay",
            profile_bundle=bundle_308,
            m2_release_path=rel_308_path,
            replay_db_path=replay_db,
            replay_format="v2",
            work_dir=tmp_path / "work_rep_308",
            include_images=False,
            use_secondary=False,
            export_predictions_path=pred_rep_308,
        )
    )
    assert rep_308_report["summary"]["failedRecords"] == 0
    assert rep_308_report["replayParity"]["checkedRecords"] == len(records)
    assert rep_308_report["replayParity"]["matchedRecords"] == len(records)
    assert rep_308_report["replayParity"]["mismatchedRecords"] == 0
    assert pred_rec.read_text(encoding="utf-8") == pred_rep_308.read_text(encoding="utf-8")

    # 2. Cold offline replay of THE EXACT SAME v2 bundle with 3.0.9 M2 release + group-index export!
    pred_rep_309 = tmp_path / "pred_rep_309.jsonl"
    gi_rep_309 = tmp_path / "gi_rep_309.json"
    rep_309_report = asyncio.run(
        run_offline_eval_v4(
            records=None,
            mode="replay",
            profile_bundle=bundle_308,
            m2_release_path=rel_309_path,
            replay_db_path=replay_db,
            replay_format="v2",
            work_dir=tmp_path / "work_rep_309",
            include_images=False,
            use_secondary=False,
            export_predictions_path=pred_rep_309,
            export_group_index_path=gi_rep_309,
        )
    )
    assert rep_309_report["summary"]["failedRecords"] == 0
    preds_309 = {json.loads(ln)["record_id"]: json.loads(ln) for ln in pred_rep_309.read_text(encoding="utf-8").splitlines() if ln.strip()}
    assert preds_309["rep_1"]["attributes"]["series"] == "MISSING"
    assert preds_309["rep_2"]["attributes"]["series"] == "VV Aurora"
    assert preds_309["rep_3"]["attributes"]["series"] == "MISSING"
    assert preds_309["rep_4"]["attributes"]["series"] == "VV"

    # 3. Also replay THE EXACT SAME v2 bundle with 3.0.9 M1 profile directly (proves 9B request payload is byte-identical!)
    pred_rep_direct = tmp_path / "pred_rep_direct.jsonl"
    rep_direct_report = asyncio.run(
        run_offline_eval_v4(
            records=None,
            mode="replay",
            profile_bundle=bundle_309,
            m2_release_path=rel_309_path,
            replay_db_path=replay_db,
            replay_format="v2",
            work_dir=tmp_path / "work_rep_direct",
            include_images=False,
            use_secondary=False,
            export_predictions_path=pred_rep_direct,
        )
    )
    assert rep_direct_report["summary"]["failedRecords"] == 0
    preds_direct = {json.loads(ln)["record_id"]: json.loads(ln) for ln in pred_rep_direct.read_text(encoding="utf-8").splitlines() if ln.strip()}
    assert preds_direct["rep_1"]["attributes"]["series"] == "MISSING"
    assert preds_direct["rep_2"]["attributes"]["series"] == "VV Aurora"
    assert preds_direct["rep_3"]["attributes"]["series"] == "MISSING"
    assert preds_direct["rep_4"]["attributes"]["series"] == "VV"


# ------------------------------------------------------------------------------
# Task 3: scripts/build_m2_release.py 3.0.9 support & summary verification
# ------------------------------------------------------------------------------


def test_task3_build_m2_release_cli_309_summary_and_reload(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify scripts/build_m2_release.py builds 3.0.9 release with equivalence, parameterized nicknames, approved rules, and R6.5 SHA-256."""
    lex_dir = _write_fictional_lexicon(tmp_path / "vocab_309", version="3.0.9")
    nick_path = _write_fictional_nickname_manifest(tmp_path / "drafts" / "nickname_surfaces_3.0.9.json", version="3.0.9")

    dec_path = tmp_path / "approved_decisions.json"
    dec_path.write_text(
        json.dumps(
            {
                "approvedRules": [
                    {
                        "ruleId": "rule_appr_style_1",
                        "attrCode": "bag_style",
                        "surface": "小篮子",
                        "ruleKind": "nickname",
                        "brandScope": "",
                        "targetConceptId": "bag_style_handbag",
                        "applicableCategories": ["箱包"],
                    }
                ]
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    out_path = tmp_path / "m2_release_309_cli.json"
    rc = build_m2_release_main(
        [
            "--release-id",
            "rel_m2_309_cli_v1",
            "--lexicon-dir",
            str(lex_dir),
            "--equivalence",
            str(lex_dir / "equivalence.json"),
            "--no-default-equivalence-exception",
            "--nickname-surfaces",
            str(nick_path),
            "--approved-decisions-json",
            str(dec_path),
            "--out",
            str(out_path),
        ]
    )
    assert rc == 0
    stdout_summary = json.loads(capsys.readouterr().out)

    lex = V4PublicLexicon(lex_dir, verify_sha256=True)
    assert lex.r65_rule_sha256 is not None

    assert stdout_summary["releaseId"] == "rel_m2_309_cli_v1"
    assert stdout_summary["lexiconVersion"] == "3.0.9"
    assert stdout_summary["r65RuleSha256"] == lex.r65_rule_sha256
    assert stdout_summary["retiredConceptCount"] == 1
    assert stdout_summary["equivalencePairCount"] == 1
    assert stdout_summary["brandOnlySurfaceCount"] == 2
    assert stdout_summary["totalApprovedRules"] == 5  # 4 nickname rules + 1 approved decision

    frozen = json.loads(out_path.read_text(encoding="utf-8"))
    assert frozen["r65RuleSha256"] == lex.r65_rule_sha256
    assert frozen["buildSummary"]["lexiconVersion"] == "3.0.9"
    assert frozen["buildSummary"]["r65RuleSha256"] == lex.r65_rule_sha256

    reloaded = load_m2_release(out_path, lexicon=lex)
    assert reloaded.lexicon_version == "3.0.9"
    assert reloaded.r65_rule_sha256 == lex.r65_rule_sha256
    assert reloaded.release_digest == frozen["releaseDigest"]

    # Tampered R6.5 SHA-256 must fail strict compile verification
    tampered = dict(frozen)
    tampered["r65RuleSha256"] = "0" * 64
    with pytest.raises(V4M2ReleaseError, match="R6.5"):
        compile_m2_release(tampered, lexicon=lex)

    # Nickname manifest targeting a retired concept must fail cleanly
    bad_nick = tmp_path / "bad_nick_309.json"
    bad_nick.write_text(
        json.dumps(
            {
                "version": "3.0.9",
                "entries": [
                    {
                        "surface": "双V",
                        "concept_id": "series_velmont_vv_retired",
                        "brand_scope": ["brand_velmont"],
                        "brand_only": True,
                        "kind": "nickname",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(V4M2ReleaseError, match="retired"):
        build_m2_candidate_release(
            release_id="rel_bad_nick_309",
            lexicon_dir=lex_dir,
            nickname_surfaces_path=bad_nick,
        )
