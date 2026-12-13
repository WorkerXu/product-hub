"""Comprehensive fictional-fixture tests for Product Hub V4 M2 Phase A.

STRICTLY fictional self-invented product texts only (zero copied real titles).
Covers:
1. M1 streaming offline_eval & precomputation sanity.
2. M2 release config & 3.0.8-style equivalence table validation + Reviewer #1 boundary.
3. Five-class per-atom keying, protected features, and multi-value null preservation.
4. Scoped nicknames, dual-slot style+series resolution, missing/conflicting brand guards,
   and Reviewer #2 unique-key & shared-style-group boundaries.
5. OOV raw evidence capture (grounded, unfolded verbatim span, B0 staged guard,
   multi-value partial OOV, structured fallback coexistence, external MISSING/null).
6. Full A10 ledger test matrix (all 11 required cases + sum-of-aliases drift detector,
   illegal cross-scope detector, WITHOUT ROWID migration, unified write entrypoint).
7. Exports: prediction groups projection, --export-group-index, A10 adapter.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

import httpx
import pytest

from product_intel.mock_model import MockModelTransport
from product_intel.model_client import ModelClient
from product_intel.offline_eval import iter_record_chunks_from_jsonl, run_offline_eval_v4
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import run_batch_v4, run_single_v4
from product_intel.v4_export import (
    export_v4_group_index_from_sqlite,
    result_to_prediction_record,
    validate_v4_prediction_record,
)
from product_intel.v4_grouping import apply_v4_m2_grouping
from product_intel.v4_ledger import build_v4_item_key, commit_v4_chunk
from product_intel.v4_lexicon import V4PublicLexicon
from product_intel.v4_m2_release import (
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    load_m2_release,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    compile_v4_bundle,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    export_predictions_from_sqlite,
)
from tools.attr_eval.schema import load_predictions_jsonl
from tools.attr_eval.score import score_a10


# ------------------------------------------------------------------------------
# Fictional synthetic lexicon builder (zero real brand/title leakage)
# ------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_fictional_lexicon_dir(
    root: Path,
    *,
    version: str = "3.0.8-test",
    series_tide_export_global: bool = False,
    series_tide_requires_brand: bool = True,
) -> Path:
    lex_dir = root / f"lex_{version}"
    lex_dir.mkdir(parents=True, exist_ok=True)

    concepts = [
        # Brands
        {
            "concept_id": "brand_solstice",
            "canonical_name": "索尔",
            "synonyms": ["Solstice", "SOLSTICE"],
            "synonym_entries": [
                {"surface": "索尔", "normalized_key": "索尔", "is_canonical": True},
                {"surface": "Solstice", "normalized_key": "solstice", "is_canonical": False},
            ],
            "applicable_attrs": ["brand"],
            "applicable_categories": ["腕表", "箱包", "首饰/饰品"],
        },
        {
            "concept_id": "brand_aurelia",
            "canonical_name": "奥瑞拉",
            "synonyms": ["Aurelia"],
            "synonym_entries": [
                {"surface": "奥瑞拉", "normalized_key": "奥瑞拉", "is_canonical": True},
                {"surface": "Aurelia", "normalized_key": "aurelia", "is_canonical": False},
            ],
            "applicable_attrs": ["brand"],
            "applicable_categories": ["腕表", "箱包", "首饰/饰品"],
        },
        {
            "concept_id": "brand_vesper",
            "canonical_name": "维斯珀",
            "synonyms": ["Vesper"],
            "synonym_entries": [
                {"surface": "维斯珀", "normalized_key": "维斯珀", "is_canonical": True},
                {"surface": "Vesper", "normalized_key": "vesper", "is_canonical": False},
            ],
            "applicable_attrs": ["brand"],
            "applicable_categories": ["腕表", "箱包"],
        },
        # Bilingual series pair for Solstice (for 3.0.8 equivalence testing!)
        {
            "concept_id": "series_solstice_starring_cn",
            "canonical_name": "星环系列",
            "synonyms": ["星环"],
            "synonym_entries": [
                {"surface": "星环系列", "normalized_key": "星环系列", "is_canonical": True},
                {"surface": "星环", "normalized_key": "星环", "is_canonical": False},
            ],
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_solstice"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_solstice_starring_en",
            "canonical_name": "StarRing",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "StarRing", "normalized_key": "starring", "is_canonical": True},
            ],
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_solstice"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Brand-scoped series for Aurelia (same nickname collision target!)
        {
            "concept_id": "series_aurelia_tide",
            "canonical_name": "潮汐系列",
            "synonyms": ["潮汐", "深海潮"],
            "synonym_entries": [
                {"surface": "潮汐系列", "normalized_key": "潮汐系列", "is_canonical": True},
                {"surface": "潮汐", "normalized_key": "潮汐", "is_canonical": False},
                {"surface": "深海潮", "normalized_key": "深海潮", "is_canonical": False},
            ],
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_aurelia"],
            "requires_brand_scope": series_tide_requires_brand,
            "export_global_key": series_tide_export_global,
        },
        # Bag series for Solstice & Aurelia (dual-slot nickname target!)
        {
            "concept_id": "series_solstice_starbasket",
            "canonical_name": "星篮经典",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "星篮经典", "normalized_key": "星篮经典", "is_canonical": True},
            ],
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_solstice"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_aurelia_moonbasket",
            "canonical_name": "月篮系列",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "月篮系列", "normalized_key": "月篮系列", "is_canonical": True},
            ],
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_aurelia"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Bag style (unscoped shared coarse group!)
        {
            "concept_id": "bag_style_handbag",
            "canonical_name": "手提包",
            "synonyms": ["拎包"],
            "synonym_entries": [
                {"surface": "手提包", "normalized_key": "手提包", "is_canonical": True},
                {"surface": "拎包", "normalized_key": "拎包", "is_canonical": False},
            ],
            "applicable_attrs": ["bag_style"],
            "applicable_categories": ["箱包"],
        },
        # Colors (coarse, shared across categories)
        {
            "concept_id": "color_black",
            "canonical_name": "黑色",
            "synonyms": ["纯黑", "墨黑"],
            "synonym_entries": [
                {"surface": "黑色", "normalized_key": "黑色", "is_canonical": True},
                {"surface": "纯黑", "normalized_key": "纯黑", "is_canonical": False},
                {"surface": "墨黑", "normalized_key": "墨黑", "is_canonical": False},
            ],
            "applicable_attrs": ["color", "dial_color", "hardware_color"],
            "applicable_categories": ["腕表", "箱包", "首饰/饰品"],
        },
        {
            "concept_id": "color_blue",
            "canonical_name": "蓝色",
            "synonyms": ["海蓝"],
            "synonym_entries": [
                {"surface": "蓝色", "normalized_key": "蓝色", "is_canonical": True},
                {"surface": "海蓝", "normalized_key": "海蓝", "is_canonical": False},
            ],
            "applicable_attrs": ["color", "dial_color"],
            "applicable_categories": ["腕表", "箱包"],
        },
        # Specific case_material hierarchy (steel -> 316L steel, 904L steel)
        {
            "concept_id": "mat_steel",
            "canonical_name": "精钢",
            "synonyms": ["不锈钢"],
            "synonym_entries": [
                {"surface": "精钢", "normalized_key": "精钢", "is_canonical": True},
                {"surface": "不锈钢", "normalized_key": "不锈钢", "is_canonical": False},
            ],
            "applicable_attrs": ["case_material", "material"],
            "applicable_categories": ["腕表", "箱包"],
        },
        {
            "concept_id": "mat_steel_316l",
            "canonical_name": "316L精钢",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "316L精钢", "normalized_key": "316l精钢", "is_canonical": True},
            ],
            "parent_concept_id": "mat_steel",
            "applicable_attrs": ["case_material"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "mat_steel_904l",
            "canonical_name": "904L精钢",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "904L精钢", "normalized_key": "904l精钢", "is_canonical": True},
            ],
            "parent_concept_id": "mat_steel",
            "applicable_attrs": ["case_material"],
            "applicable_categories": ["腕表"],
        },
        # Movement type hierarchy (mechanical -> manual / automatic)
        {
            "concept_id": "mv_mech",
            "canonical_name": "机械",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "机械", "normalized_key": "机械", "is_canonical": True},
            ],
            "applicable_attrs": ["movement_type"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "mv_manual",
            "canonical_name": "手动机械",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "手动机械", "normalized_key": "手动机械", "is_canonical": True},
            ],
            "parent_concept_id": "mv_mech",
            "applicable_attrs": ["movement_type"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "mv_auto",
            "canonical_name": "自动机械",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "自动机械", "normalized_key": "自动机械", "is_canonical": True},
            ],
            "parent_concept_id": "mv_mech",
            "applicable_attrs": ["movement_type"],
            "applicable_categories": ["腕表"],
        },
        # Multi-value functions
        {
            "concept_id": "fn_date",
            "canonical_name": "日期显示",
            "synonyms": ["日历"],
            "synonym_entries": [
                {"surface": "日期显示", "normalized_key": "日期显示", "is_canonical": True},
                {"surface": "日历", "normalized_key": "日历", "is_canonical": False},
            ],
            "applicable_attrs": ["functions"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "fn_chrono",
            "canonical_name": "计时",
            "synonyms": ["计时码表"],
            "synonym_entries": [
                {"surface": "计时", "normalized_key": "计时", "is_canonical": True},
                {"surface": "计时码表", "normalized_key": "计时码表", "is_canonical": False},
            ],
            "applicable_attrs": ["functions"],
            "applicable_categories": ["腕表"],
        },
        {
            "concept_id": "fn_moonphase",
            "canonical_name": "月相",
            "synonyms": [],
            "synonym_entries": [
                {"surface": "月相", "normalized_key": "月相", "is_canonical": True},
            ],
            "applicable_attrs": ["functions"],
            "applicable_categories": ["腕表"],
        },
    ]

    concepts_doc = {
        "version": version,
        "normalization_rule": "R9.1",
        "id_mappings": {},
        "concepts": concepts,
    }
    norm_doc = {
        "version": version,
        "normalization_algorithm": {
            "rule_id": "R9.1",
            "punct_map": {"×": "*", "＊": "*", "（": "(", "）": ")"},
            "trad_to_simp_map": {"黑": "黑", "藍": "蓝", "鋼": "钢", "錶": "表", "環": "环"},
            "tm_sentinel": "U+E000",
            "test_vectors": [{"a": "316L 精鋼", "b": "316l 精钢", "expected_equal": True}],
        },
        "rules": [
            {"rule_id": "R3.2", "params": {"placeholders": ["无", "未知", "N/A", "其他"]}},
        ],
    }
    open_doc = {
        "version": version,
        "open_attributes": {
            "model_code": {
                "eval_bucket": "A2/A3",
                "categories": ["腕表", "箱包"],
                "evidence_policy": "text_or_structured_only",
                "validation_regex": r"^(?=.*[a-z1-9])(?:[a-z0-9][a-z0-9 ./\-_]*[a-z0-9]|[a-z0-9]{2,})$",
            },
            "case_diameter_mm": {
                "eval_bucket": "A4",
                "categories": ["腕表"],
                "evidence_policy": "text_or_structured_only",
                "required_units": ["mm", "毫米"],
                "canonical_unit": "mm",
                "validation_regex": r"^\d+(?:\.\d+)?(?:\s*[*x×]\s*\d+(?:\.\d+)?)?\s*(?:mm|毫米)$",
            },
            "dimensions_cm": {
                "eval_bucket": "A4",
                "categories": ["箱包"],
                "evidence_policy": "text_or_structured_only",
                "required_units": ["cm", "厘米", "mm", "毫米"],
                "canonical_unit": "cm",
                "validation_regex": r"^\d+(?:\.\d+)?(?:\s*[*x×]\s*\d+(?:\.\d+)?){0,2}\s*(?:cm|厘米|mm|毫米)$",
            },
            "season_year": {
                "eval_bucket": "A4",
                "categories": ["箱包"],
                "evidence_policy": "text_or_structured_only",
                "validation_regex": r"^(?:(?:19|20)\d{2}年?|(?:ss|fw)\d{2})$",
            },
            "ring_or_size": {
                "eval_bucket": "A4",
                "categories": ["首饰/饰品"],
                "evidence_policy": "text_or_structured_only",
                "validation_regex": r"^(?:均码|f|\d+(?:\.\d+)?\s*(?:号|码|cm|厘米|mm|毫米)?)$",
            },
        },
    }

    (lex_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "normalization_and_rules.json").write_text(json.dumps(norm_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "open_value_rules.json").write_text(json.dumps(open_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest_doc = {
        "version": version,
        "id_mappings": {},
        "files": {
            "concepts.json": {"sha256": _sha256_file(lex_dir / "concepts.json")},
            "normalization_and_rules.json": {"sha256": _sha256_file(lex_dir / "normalization_and_rules.json")},
            "open_value_rules.json": {"sha256": _sha256_file(lex_dir / "open_value_rules.json")},
        },
    }
    (lex_dir / "manifest.json").write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return lex_dir


def _make_v4_settings() -> dict[str, Any]:
    return {
        **DEFAULT_MODEL_SETTINGS,
        "engineMode": "v4",
        "defaultModel": {
            **DEFAULT_MODEL_SETTINGS["defaultModel"],
            "baseUrl": "http://mock.offline.local/v1",
            "model": "WeMM-Ecom-9B-FP8",
        },
        "advancedModel": {
            **DEFAULT_MODEL_SETTINGS["advancedModel"],
            "enabled": True,
            "baseUrl": "http://mock.offline.local/v1",
            "model": "Qwen3-VL-4B-Instruct-FP8",
            "enableThinking": False,
        },
    }


def _json_completion_response(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "mock_m2_test",
            "object": "chat.completion",
            "model": "mock-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        },
    )


# ------------------------------------------------------------------------------
# 1. M2 Release Loader & Equivalence Table Strict Validation (3.0.8 ready)
# ------------------------------------------------------------------------------


def test_m2_release_equivalence_validation_and_sha256(tmp_path: Path) -> None:
    lex_dir = _build_fictional_lexicon_dir(tmp_path)
    lex = V4PublicLexicon(lex_dir, verify_sha256=True)

    # Valid external equivalence table with SHA-256 verification
    eq_file = tmp_path / "eq_308.json"
    eq_file.write_text(
        json.dumps({"id_mappings": {"series_solstice_starring_en": "series_solstice_starring_cn"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    eq_sha = _sha256_file(eq_file)

    rel = compile_m2_release(
        {
            "releaseId": "rel_valid_1",
            "lexiconDir": str(lex_dir),
            "lexiconVersion": "3.0.8-test",
            "lexiconManifestSha256": lex.manifest_sha256,
            "equivalenceTablePath": str(eq_file),
            "equivalenceTableSha256": eq_sha,
            "approvedRules": [
                {
                    "ruleId": "r_nick_solstice",
                    "attrCode": "series",
                    "surface": "翠环",
                    "ruleKind": "nickname",
                    "brandScope": "brand_solstice",
                    "targetConceptId": "series_solstice_starring_en",  # resolves through equivalence -> cn!
                }
            ],
        }
    )
    assert rel.resolve_representative_concept_id("series_solstice_starring_en") == "series_solstice_starring_cn"
    rule = rel.lookup_approved_rule("series", "brand:brand_solstice", "翠环")
    assert rule is not None
    assert rule.target_concept_id == "series_solstice_starring_cn"

    # Bad equivalence SHA-256 -> rejected
    with pytest.raises(V4M2ReleaseError, match="SHA-256 mismatch"):
        compile_m2_release(
            {
                "releaseId": "rel_bad_sha",
                "lexiconDir": str(lex_dir),
                "equivalenceTablePath": str(eq_file),
                "equivalenceTableSha256": "0" * 64,
            }
        )

    # Unknown target concept -> rejected
    with pytest.raises(V4M2ReleaseError, match="does not exist"):
        compile_m2_release(
            {
                "releaseId": "rel_unknown_target",
                "equivalenceTable": {"series_old_ghost": "series_nonexistent"},
            },
            lexicon=lex,
        )

    # Cross-attribute merge -> rejected
    with pytest.raises(V4M2ReleaseError, match="cross-attribute"):
        compile_m2_release(
            {
                "releaseId": "rel_cross_attr",
                "equivalenceTable": {"bag_style_handbag": "color_black"},
            },
            lexicon=lex,
        )

    # Cross-brand merge -> rejected
    with pytest.raises(V4M2ReleaseError, match="cross-brand"):
        compile_m2_release(
            {
                "releaseId": "rel_cross_brand",
                "equivalenceTable": {"series_solstice_starring_en": "series_aurelia_tide"},
            },
            lexicon=lex,
        )

    # Hierarchy collapse (ancestor <-> descendant) -> rejected
    with pytest.raises(V4M2ReleaseError, match="hierarchy collapse"):
        compile_m2_release(
            {
                "releaseId": "rel_hier_collapse",
                "equivalenceTable": {"mat_steel_316l": "mat_steel"},
            },
            lexicon=lex,
        )

    # Multi-target conflict -> rejected
    with pytest.raises(V4M2ReleaseError, match="multi-target"):
        compile_m2_release(
            {
                "releaseId": "rel_multi_target",
                "equivalenceTable": {"pairs": [["old_x", "color_black"], ["old_x", "color_blue"]]},
            },
            lexicon=lex,
        )

    # Cycles (self-loop & 2-hop cycle) -> rejected
    with pytest.raises(V4M2ReleaseError, match="cycle"):
        compile_m2_release(
            {"releaseId": "rel_self_cycle", "equivalenceTable": {"color_black": "color_black"}},
            lexicon=lex,
        )
    with pytest.raises(V4M2ReleaseError, match="cycle"):
        compile_m2_release(
            {
                "releaseId": "rel_2hop_cycle",
                "equivalenceTable": {
                    "series_solstice_starring_en": "series_solstice_starring_cn",
                    "series_solstice_starring_cn": "series_solstice_starring_en",
                },
            },
            lexicon=lex,
        )

    # Conflicting approved rules on same (attr, scope, normalized_surface) -> rejected
    with pytest.raises(V4M2ReleaseError, match="Conflicting approved rules"):
        compile_m2_release(
            {
                "releaseId": "rel_conflict_rules",
                "approvedRules": [
                    {
                        "ruleId": "r1",
                        "attrCode": "color",
                        "surface": "暗曜色",
                        "ruleKind": "synonym",
                        "targetConceptId": "color_black",
                    },
                    {
                        "ruleId": "r2",
                        "attrCode": "color",
                        "surface": "暗曜色",
                        "ruleKind": "synonym",
                        "targetConceptId": "color_blue",
                    },
                ],
            },
            lexicon=lex,
        )


# ------------------------------------------------------------------------------
# 2. Five-Class Keying, Equivalence Boundary (Reviewer #1), & Protected Features
# ------------------------------------------------------------------------------


def test_five_class_keying_protected_features_and_equivalence_boundary(tmp_path: Path) -> None:
    lex_dir = _build_fictional_lexicon_dir(tmp_path)
    lex = V4PublicLexicon(lex_dir, verify_sha256=True)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    rel = compile_m2_release(
        {
            "releaseId": "rel_five_class",
            "equivalenceTable": {"series_solstice_starring_en": "series_solstice_starring_cn"},
            "approvedRules": [
                {
                    "ruleId": "r_nick_emerald",
                    "attrCode": "series",
                    "surface": "翠环",
                    "ruleKind": "nickname",
                    "brandScope": "brand_solstice",
                    "targetConceptId": "series_solstice_starring_cn",
                },
                {
                    # Attempt to map a bare steel surface via approved rule -> protected guard must block if 904L attached
                    "ruleId": "r_mat_plain",
                    "attrCode": "case_material",
                    "surface": "特钢",
                    "ruleKind": "synonym",
                    "targetConceptId": "mat_steel",
                },
            ],
        },
        lexicon=lex,
    )

    # Item A: M1 already matched 3.0.7 concept `series_solstice_starring_en` ("StarRing") + specific 316L + measure + identifier + multi-value
    item_a = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "fc_a",
            "status": "ok",
            "category": "腕表",
            "attributes": {
                "brand": {"status": "ok", "value": "索尔", "rawValue": "Solstice", "conceptId": "brand_solstice"},
                "series": {"status": "ok", "value": "StarRing", "rawValue": "StarRing", "conceptId": "series_solstice_starring_en"},
                "case_material": {"status": "ok", "value": "316L精钢", "rawValue": "316L精钢", "conceptId": "mat_steel_316l"},
                "movement_type": {"status": "ok", "value": "手动机械", "rawValue": "手动机械", "conceptId": "mv_manual"},
                "model_code": {"status": "ok", "value": "SR-0010A", "rawValue": "SR-0010A"},
                "case_diameter_mm": {
                    "status": "ok",
                    "value": "40毫米",
                    "parsedValue": {"axes": ["40.00"], "axisNames": ["width"], "unit": "毫米"},
                },
                "dial_color": {"status": "ok", "value": "黑色", "rawValue": "纯黑", "conceptId": "color_black"},
                "functions": {"status": "ok", "value": ["日期显示", "未知异能", "计时"], "multiValue": True},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "Solstice StarRing 316L精钢 手动机械 SR-0010A 40毫米 纯黑"},
    )

    # Reviewer #1: M1-valid 3.0.7 attribute value MUST NOT be overwritten, ONLY groups mapped to rep ID!
    assert item_a["attributes"]["series"]["value"] == "StarRing"
    assert item_a["groups"]["series"]["targetConceptId"] == "series_solstice_starring_cn"
    assert "series" not in item_a["m2RuleFilledAttrs"]

    # Item B: Matches "星环" (canonical cn concept) + 904L精钢 + 机械 + lowercase model_code + 40.00mm
    item_b = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "fc_b",
            "status": "ok",
            "category": "腕表",
            "attributes": {
                "brand": {"status": "ok", "value": "索尔", "rawValue": "索尔", "conceptId": "brand_solstice"},
                "series": {"status": "ok", "value": "星环系列", "rawValue": "星环", "conceptId": "series_solstice_starring_cn"},
                "case_material": {"status": "ok", "value": "904L精钢", "rawValue": "904L精钢", "conceptId": "mat_steel_904l"},
                "movement_type": {"status": "ok", "value": "机械", "rawValue": "机械", "conceptId": "mv_mech"},
                "model_code": {"status": "ok", "value": "sr-0010a", "rawValue": "sr-0010a"},
                "case_diameter_mm": {
                    "status": "ok",
                    "value": "40mm",
                    "parsedValue": {"axes": ["40"], "axisNames": ["width"], "unit": "mm"},
                },
                "dial_color": {"status": "ok", "value": "黑色", "rawValue": "墨黑", "conceptId": "color_black"},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "索尔 星环 904L精钢 机械 sr-0010a 40mm 墨黑"},
    )

    # Equivalent bilingual series produce IDENTICAL group_code!
    assert item_a["groups"]["series"]["groupCode"] == item_b["groups"]["series"]["groupCode"]
    # Specific grades & hierarchy NEVER collapse: 316L != 904L; 手动机械 != 机械
    assert item_a["groups"]["case_material"]["groupCode"] != item_b["groups"]["case_material"]["groupCode"]
    assert item_a["groups"]["movement_type"]["groupCode"] != item_b["groups"]["movement_type"]["groupCode"]
    # Case-insensitive identifier equivalence (preserving leading zeros!)
    assert item_a["groups"]["model_code"]["groupCode"] == item_b["groups"]["model_code"]["groupCode"]
    # Leading-zero preservation: SR-0010A != SR-10A
    item_c = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "fc_c",
            "status": "ok",
            "category": "腕表",
            "attributes": {"model_code": {"status": "ok", "value": "SR-10A"}},
            "oovEvidences": [],
        },
        field_texts={"title": "SR-10A"},
    )
    assert item_a["groups"]["model_code"]["groupCode"] != item_c["groups"]["model_code"]["groupCode"]
    # Decimal measure equivalence: 40.00毫米 == 40mm
    assert item_a["groups"]["case_diameter_mm"]["groupCode"] == item_b["groups"]["case_diameter_mm"]["groupCode"]

    # Multi-axis order preservation: 25*14*9cm != 14*25*9cm, while 25.00*14.00*9.00厘米 == 25*14*9cm
    bag_dim_1 = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dim_1",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "dimensions_cm": {
                    "status": "ok",
                    "value": "25*14*9cm",
                    "parsedValue": {"axes": ["25.00", "14.00", "9.00"], "axisNames": ["length", "width", "height"], "unit": "厘米"},
                },
                "color": {"status": "ok", "value": "黑色", "conceptId": "color_black"},
                "hardware_color": {"status": "ok", "value": "黑色", "conceptId": "color_black"},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "黑色包 25.00*14.00*9.00厘米"},
    )
    bag_dim_2 = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dim_2",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "dimensions_cm": {
                    "status": "ok",
                    "value": "25*14*9cm",
                    "parsedValue": {"axes": ["25", "14", "9"], "axisNames": ["length", "width", "height"], "unit": "cm"},
                },
            },
            "oovEvidences": [],
        },
        field_texts={"title": "25*14*9cm"},
    )
    bag_dim_swapped = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dim_3",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "dimensions_cm": {
                    "status": "ok",
                    "value": "14*25*9cm",
                    "parsedValue": {"axes": ["14", "25", "9"], "axisNames": ["length", "width", "height"], "unit": "cm"},
                },
            },
            "oovEvidences": [],
        },
        field_texts={"title": "14*25*9cm"},
    )
    assert bag_dim_1["groups"]["dimensions_cm"]["groupCode"] == bag_dim_2["groups"]["dimensions_cm"]["groupCode"]
    assert bag_dim_1["groups"]["dimensions_cm"]["groupCode"] != bag_dim_swapped["groups"]["dimensions_cm"]["groupCode"]
    # Same numbers with DIFFERENT axis roles (L*W*H vs W*H*D) get distinct groupCodes AND distinct alias keys!
    bag_dim_whd = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dim_4",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "dimensions_cm": {
                    "status": "ok",
                    "value": "25*14*9cm",
                    "parsedValue": {"axes": ["25", "14", "9"], "axisNames": ["width", "height", "depth"], "unit": "cm"},
                },
            },
            "oovEvidences": [],
        },
        field_texts={"title": "宽25*高14*深9cm"},
    )
    assert bag_dim_1["groups"]["dimensions_cm"]["groupCode"] != bag_dim_whd["groups"]["dimensions_cm"]["groupCode"]
    assert bag_dim_1["groups"]["dimensions_cm"]["normalizedAlias"] != bag_dim_whd["groups"]["dimensions_cm"]["normalizedAlias"]
    # color vs hardware_color vs dial_color NEVER collide!
    assert bag_dim_1["groups"]["color"]["groupCode"] != bag_dim_1["groups"]["hardware_color"]["groupCode"]
    assert bag_dim_1["groups"]["color"]["groupCode"] != item_a["groups"]["dial_color"]["groupCode"]

    # Multi-value prediction projection preserves explicit null middle slot and validates in BOTH validators!
    pred_a = result_to_prediction_record(item_a, multi_group_format="list")
    assert len(pred_a["groups"]["functions"]) == 3
    assert pred_a["groups"]["functions"][0] is not None
    assert pred_a["groups"]["functions"][1] is None
    assert pred_a["groups"]["functions"][2] is not None
    assert validate_v4_prediction_record(pred_a) == []
    pred_path = tmp_path / "preds_mv.jsonl"
    pred_path.write_text(json.dumps(pred_a, ensure_ascii=False) + "\n", encoding="utf-8")
    loaded_preds = load_predictions_jsonl(pred_path)
    assert loaded_preds["fc_a"].paired_multivalue["functions"][1] == ("未知异能", None)

    # Protected feature guard blocks approved rule from stripping attached 904L grade
    item_pf = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "pf_1",
            "status": "ok",
            "category": "腕表",
            "attributes": {"case_material": {"status": "missing", "value": None}},
            "oovEvidences": [],
        },
        field_texts={"title": "索尔 腕表 904L特钢表壳"},
    )
    assert item_pf["attributes"]["case_material"]["status"] == "missing"


# ------------------------------------------------------------------------------
# 3. Scoped Nicknames, Dual-Slot Matching, Brand Guards, & Reviewer #2 Boundary
# ------------------------------------------------------------------------------


def test_scoped_nicknames_dual_slot_brand_guards_and_narrowed_rule_boundary(tmp_path: Path) -> None:
    lex_dir = _build_fictional_lexicon_dir(tmp_path, series_tide_export_global=False, series_tide_requires_brand=True)
    lex = V4PublicLexicon(lex_dir, verify_sha256=True)
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))

    rel = compile_m2_release(
        {
            "releaseId": "rel_nick_1",
            "approvedRules": [
                # Dual-slot surface "星篮": shared bag_style + brand-specific series for Solstice & Aurelia!
                {
                    "ruleId": "r_style_starbasket",
                    "attrCode": "bag_style",
                    "surface": "星篮",
                    "ruleKind": "nickname",
                    "brandScope": "brand_solstice",  # Brand-scoped alias -> unscoped shared style group (LEGAL!)
                    "targetConceptId": "bag_style_handbag",
                    "applicableCategories": ["箱包"],
                    "allowedFields": ["title", "series_name"],
                },
                {
                    "ruleId": "r_series_solstice_starbasket",
                    "attrCode": "series",
                    "surface": "星篮",
                    "ruleKind": "nickname",
                    "brandScope": "brand_solstice",
                    "targetConceptId": "series_solstice_starbasket",
                },
                {
                    "ruleId": "r_series_aurelia_starbasket",
                    "attrCode": "series",
                    "surface": "星篮",
                    "ruleKind": "nickname",
                    "brandScope": "brand_aurelia",
                    "targetConceptId": "series_aurelia_moonbasket",
                },
                # Narrowed unscoped rule (Reviewer #2): only valid on title field in 箱包
                {
                    "ruleId": "r_narrow_cloud",
                    "attrCode": "bag_style",
                    "surface": "云朵袋",
                    "ruleKind": "nickname",
                    "targetConceptId": "bag_style_handbag",
                    "applicableCategories": ["箱包"],
                    "allowedFields": ["title"],
                },
            ],
        },
        lexicon=lex,
    )

    # 3a. Dual-slot hit on Solstice bag: BOTH bag_style AND series populated with independent verbatim evidence!
    dual_sol = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dual_1",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "brand": {"status": "ok", "value": "索尔", "conceptId": "brand_solstice"},
                "bag_style": {"status": "missing", "value": None},
                "series": {"status": "missing", "value": None},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "索尔 星篮 黑色 中号"},
    )
    assert dual_sol["attributes"]["bag_style"]["value"] == "手提包"
    assert dual_sol["attributes"]["bag_style"]["m2RuleFilled"] is True
    assert dual_sol["attributes"]["bag_style"]["span"] == "星篮"
    assert dual_sol["attributes"]["series"]["value"] == "星篮经典"
    assert dual_sol["attributes"]["series"]["m2RuleFilled"] is True
    assert dual_sol["attributes"]["series"]["span"] == "星篮"
    assert dual_sol["groups"]["bag_style"]["scopeKey"] == ""
    assert dual_sol["groups"]["bag_style"]["aliasScopeKey"] == "brand:brand_solstice"
    assert dual_sol["groups"]["series"]["scopeKey"] == "brand:brand_solstice"

    # 3b. Same nickname under Aurelia routes to Aurelia's distinct series (ZERO cross-brand collision!)
    dual_aur = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dual_2",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "brand": {"status": "ok", "value": "奥瑞拉", "conceptId": "brand_aurelia"},
                "bag_style": {"status": "ok", "value": "手提包", "conceptId": "bag_style_handbag"},
                "series": {"status": "missing", "value": None},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "奥瑞拉 星篮 手提包"},
    )
    assert dual_aur["attributes"]["series"]["value"] == "月篮系列"
    assert dual_aur["groups"]["series"]["groupCode"] != dual_sol["groups"]["series"]["groupCode"]
    # Both share the same unscoped bag_style group!
    assert dual_aur["groups"]["bag_style"]["groupCode"] == dual_sol["groups"]["bag_style"]["groupCode"]

    # 3c. Third brand without rule -> series stays MISSING
    third_brand = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "dual_3",
            "status": "ok",
            "category": "箱包",
            "attributes": {
                "brand": {"status": "ok", "value": "维斯珀", "conceptId": "brand_vesper"},
                "series": {"status": "missing", "value": None},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "维斯珀 星篮 黑色"},
    )
    assert third_brand["attributes"]["series"]["status"] == "missing"
    assert "series" not in third_brand["groups"]

    # 3d. Missing brand OR conflicting (`unverifiable`) brand -> nickname MUST NOT fall into series!
    for rid, b_slot in (
        ("no_brand", {"status": "missing", "value": None}),
        ("conflict_brand", {"status": "unverifiable", "value": "无法判定"}),
    ):
        res_nb = apply_v4_m2_grouping(
            compiled=compiled,
            m2_release=rel,
            item_result={
                "recordId": rid,
                "status": "ok",
                "category": "箱包",
                "attributes": {
                    "brand": b_slot,
                    "series": {"status": "missing", "value": None},
                },
                "oovEvidences": [],
            },
            field_texts={"title": "星篮 黑色"},
        )
        assert res_nb["attributes"]["series"]["status"] == "missing"
        assert "series" not in res_nb["groups"]

    # 3e. Reviewer #2: narrowed rule (`allowedFields=["title"]`) does NOT match `remark` field,
    # AND MUST NOT create a pending alias/group on the same unique alias key!
    narrow_miss = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "narrow_1",
            "status": "ok",
            "category": "箱包",
            "attributes": {"bag_style": {"status": "missing", "value": None}},
            "oovEvidences": [
                {
                    "attrCode": "bag_style",
                    "rawValue": "云朵袋",
                    "normalizedSurface": "云朵袋",
                    "span": "云朵袋",
                    "source": "text",
                    "sourceField": "remark",
                    "revertedToStructured": False,
                }
            ],
        },
        field_texts={"remark": "云朵袋 黑色"},
    )
    assert narrow_miss["attributes"]["bag_style"]["status"] == "missing"
    assert "bag_style" not in narrow_miss["groups"]  # No pending alias collision!
    assert len(narrow_miss["oovEvidences"]) == 1  # Evidence preserved for pi_items!

    # 3f. 3.0.8 cross-scope old hit re-verification: `series_aurelia_tide` requires brand in 3.0.8 ->
    # item without brand gets invalidated; item WITH brand Aurelia succeeds!
    reverify_no_brand = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=rel,
        item_result={
            "recordId": "rev_1",
            "status": "ok",
            "category": "腕表",
            "attributes": {
                "brand": {"status": "missing", "value": None},
                "series": {"status": "ok", "value": "深海潮", "conceptId": "series_aurelia_tide"},
            },
            "oovEvidences": [],
        },
        field_texts={"title": "深海潮 腕表"},
    )
    assert reverify_no_brand["attributes"]["series"]["status"] == "missing"
    assert "series" not in reverify_no_brand["groups"]


# ------------------------------------------------------------------------------
# 4. OOV Raw Evidence Capture (§4.3) & External MISSING/null Projection
# ------------------------------------------------------------------------------


def test_oov_raw_evidence_capture_and_external_projection(tmp_path: Path) -> None:
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    base_rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)

    # Fictional watch with:
    # - Traditional Chinese OOV series "星淵傳奇" in title (grounded verbatim -> recovered unfolded!)
    # - Multi-value functions: 2 valid ("日期显示", "计时") + 1 OOV ("星象脉冲")
    def _mock_llm(body: dict[str, Any], _n: int) -> httpx.Response:
        schema_name = body.get("response_format", {}).get("json_schema", {}).get("name", "")
        if schema_name == "v4_route_classification":
            return _json_completion_response(
                {
                    "saleObject": "腕表",
                    "evidence": "腕表",
                    "relation": "primary_product",
                    "category": "腕表",
                    "textImageConflict": False,
                    "confidence": 0.99,
                }
            )
        req_keys = (
            body.get("response_format", {})
            .get("json_schema", {})
            .get("schema", {})
            .get("required", [])
        )
        props = (
            body.get("response_format", {})
            .get("json_schema", {})
            .get("schema", {})
            .get("properties", {})
        )
        known: dict[str, dict[str, Any]] = {
            "brand": {"source_field": "title", "span": "劳力士", "value": "劳力士"},
            "series": {"source_field": "title", "span": "星蓝传奇", "value": "星蓝传奇"},
            "case_material": {"source_field": "title", "span": "316L精钢", "value": "316L精钢"},
            "dial_color": {"source_field": "title", "span": "黑色", "value": "黑色"},
            "movement_type": {"source_field": "title", "span": "自动机械", "value": "自动机械"},
            "functions": {"source_field": "title", "span": "日期显示 计时 星象脉冲", "values": ["日期显示", "计时", "星象脉冲"]},
        }
        out: dict[str, Any] = {}
        for k in req_keys:
            if k in known:
                out[k] = known[k]
            elif "values" in (props.get(k, {}).get("properties") or {}):
                out[k] = {"source_field": "", "span": "", "values": []}
            else:
                out[k] = {"source_field": "", "span": "", "value": None}
        return _json_completion_response(out)

    transport = MockModelTransport(fault_injector=_mock_llm)
    client = ModelClient(settings=_make_v4_settings(), transport=transport)

    rec = {
        "recordId": "oov_rec_1",
        "sourceDataset": "xbiao_watch_products",
        "item": {
            "brand_name": "劳力士",
            "title": "劳力士 腕表 星藍傳奇 316L精钢 黑色 自动机械 日期显示 计时 星象脉冲",
        },
        "images": [],
    }

    store = ProductIntelStore(tmp_path / "oov_store")
    _, compiled_stored = import_v4_bundle_to_store(
        store, load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR), import_vocab=False
    )
    res = asyncio.run(
        run_single_v4(
            compiled=compiled_stored,
            record=rec,
            model_client=client,
            allow_visual_routing=False,
            store=store,
            persist_result=True,
            m2_release=base_rel,
        )
    )
    assert res["status"] == "ok"
    # M1 attributes: unapproved OOV series is missing; valid multi-value functions preserved (M1 A2 intact!)
    assert res["attributes"]["series"]["status"] == "missing"
    assert res["attributes"]["functions"]["value"] == ["日期显示", "计时"]

    # OOV raw evidences captured BEFORE clearing with original unfolded Traditional Chinese span!
    oov_by_attr = {e["attrCode"]: e for e in res["oovEvidences"]}
    assert "series" in oov_by_attr
    assert oov_by_attr["series"]["span"] == "星藍傳奇"
    assert oov_by_attr["series"]["sourceField"] == "title"
    assert oov_by_attr["series"]["spanCodepoints"] is not None
    assert "functions" in oov_by_attr
    assert oov_by_attr["functions"]["rawValue"] == "星象脉冲"
    assert oov_by_attr["functions"]["isMultiAtom"] is True

    # Internal groups hold pending OOV group for series AND pending multi-value atom for functions
    assert res["groups"]["series"]["isPendingOov"] is True
    assert res["groups"]["series"]["status"] == "pending"
    assert isinstance(res["groups"]["functions"], dict)
    assert len(res["groups"]["functions"]["items"]) == 2
    assert len(res["groups"]["functions"]["pending"]) == 1

    # External prediction projection: pending-only OOV exports MISSING / null, and multi-value hides pending!
    pred = result_to_prediction_record(res, multi_group_format="list")
    assert pred["attributes"]["series"] == "MISSING"
    assert pred["groups"]["series"] is None
    assert pred["attributes"]["functions"] == ["日期显示", "计时"]
    assert isinstance(pred["groups"]["functions"], list) and len(pred["groups"]["functions"]) == 2
    assert all(isinstance(g, str) for g in pred["groups"]["functions"])
    assert validate_v4_prediction_record(pred) == []

    # A10 ledger reconciles BOTH active AND pending groups cleanly!
    a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=compiled_stored.profile_id))
    assert a10["status"] == "pass"
    assert a10["drift_groups"] == 0
    assert a10["incomplete_groups"] == 0
    assert a10["material_conflict_groups"] == 0
    assert a10["missing_groups"] == 0


# ------------------------------------------------------------------------------
# 5. Unified Entrypoint: Single vs Batch vs Dry-Run (persistResult=False)
# ------------------------------------------------------------------------------


def test_unified_entrypoint_single_batch_and_dry_run_identical_group_codes(tmp_path: Path) -> None:
    store_single = ProductIntelStore(tmp_path / "single_db")
    store_batch = ProductIntelStore(tmp_path / "batch_db")
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    _, comp_s = import_v4_bundle_to_store(store_single, bundle)
    _, comp_b = import_v4_bundle_to_store(store_batch, bundle)
    rel_s = build_base_m2_release_from_lexicon(comp_s.lexicon, profile=comp_s)
    rel_b = build_base_m2_release_from_lexicon(comp_b.lexicon, profile=comp_b)

    rec = {
        "recordId": "uni_1",
        "sourceDataset": "xbiao_watch_products",
        "item": {
            "brand_name": "劳力士",
            "case_diameter_raw": "40毫米",
            "case_material": "316L精钢",
            "dial_color": "黑色",
            "functions": ["日期显示", "计时"],
            "title": "劳力士 40毫米 316L精钢 黑色 日期显示 计时",
        },
        "images": [],
    }

    mc_dry = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(record_requests=False))
    mc_s = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(record_requests=False))
    mc_b = ModelClient(settings=_make_v4_settings(), transport=MockModelTransport(record_requests=False))

    res_dry = asyncio.run(
        run_single_v4(
            compiled=comp_s,
            record=rec,
            model_client=mc_dry,
            allow_visual_routing=False,
            store=store_single,
            persist_result=False,
            m2_release=rel_s,
        )
    )
    # Dry-run MUST NOT write anything to SQLite!
    with closing(sqlite3.connect(str(store_single.db_path))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pi_items").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM pi_item_observations").fetchone()[0] == 0

    res_single = asyncio.run(
        run_single_v4(
            compiled=comp_s,
            record=rec,
            model_client=mc_s,
            allow_visual_routing=False,
            store=store_single,
            persist_result=True,
            m2_release=rel_s,
        )
    )
    batch_out = asyncio.run(
        run_batch_v4(
            compiled=comp_b,
            records=[rec],
            model_client=mc_b,
            concurrency=1,
            allow_visual_routing=False,
            store=store_batch,
            persist_result=True,
            m2_release=rel_b,
            compact_trace=True,
        )
    )
    res_batch = batch_out["items"][0]

    # Dry-run, single persist, and batch persist return the EXACT SAME logical group codes!
    pred_dry = result_to_prediction_record(res_dry)
    pred_single = result_to_prediction_record(res_single)
    pred_batch = result_to_prediction_record(res_batch)
    assert pred_dry["groups"] == pred_single["groups"] == pred_batch["groups"]
    assert pred_dry["groups"]["brand"] is not None

    # Verify batch trace_json is compacted while bound_fields_json is lossless
    with closing(sqlite3.connect(str(store_batch.db_path))) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT bound_fields_json, trace_json, routed_category, canonical_brand FROM pi_items").fetchone()
        assert row is not None
        bf = json.loads(row["bound_fields_json"])
        tr = json.loads(row["trace_json"])
        assert "title" in bf and "40毫米" in bf["title"]
        assert "extract" not in tr  # Compact batch trace stripped bulky extract internals
        assert row["routed_category"] == "腕表"
        assert row["canonical_brand"] is not None


# ------------------------------------------------------------------------------
# 6. Full A10 Ledger Matrix (ALL 11 Required Cases + Bug Detectors + Migration)
# ------------------------------------------------------------------------------


def _make_ledger_item(
    *,
    compiled: Any,
    rel: Any,
    record_id: str,
    dataset: str = "ds_alpha",
    category: str = "腕表",
    attributes: dict[str, Any] | None = None,
    oov_evidences: list[dict[str, Any]] | None = None,
    status: str = "ok",
    field_texts: dict[str, str] | None = None,
    extra_groups: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if status != "ok":
        res = {
            "recordId": record_id,
            "sourceDataset": dataset,
            "status": "failed",
            "category": "FAILED",
            "attributes": {},
            "groups": {},
            "oovEvidences": [],
            "contentHash": f"hash_{dataset}_{record_id}",
            "failedStep": "text_extract",
            "errorType": "timeout",
            "errorMessage": "simulated timeout",
            "trace": {"engine": "v4"},
        }
    else:
        raw_res = {
            "recordId": record_id,
            "sourceDataset": dataset,
            "status": "ok",
            "category": category,
            "attributes": attributes or {},
            "groups": {},
            "oovEvidences": oov_evidences or [],
            "contentHash": f"hash_{dataset}_{record_id}",
            "trace": {"engine": "v4", "route": {"method": "cpu", "category": category}},
        }
        res = apply_v4_m2_grouping(
            compiled=compiled,
            m2_release=rel,
            item_result=raw_res,
            field_texts=field_texts or {"title": "fictional item"},
        )
        if extra_groups:
            res["groups"].update(extra_groups)
    return {
        "result": res,
        "fieldTexts": field_texts or {"title": "fictional item"},
        "images": [],
        "itemKey": build_v4_item_key(
            source_dataset=dataset,
            source_record_id=record_id,
            content_hash=f"hash_{dataset}_{record_id}",
        ),
    }


def _assert_a10_pass(db_path: Path, profile_id: str) -> dict[str, Any]:
    snap = export_ledger_snapshot_from_sqlite(db_path, profile_id=profile_id)
    res = score_a10(snap)
    assert res["status"] == "pass", f"A10 failed: {res}"
    assert res["drift_groups"] == 0
    assert res["incomplete_groups"] == 0
    assert res["material_conflict_groups"] == 0
    assert res["missing_groups"] == 0
    return res


def test_a10_ledger_full_11_case_matrix_and_bug_detectors(tmp_path: Path) -> None:
    lex_dir = _build_fictional_lexicon_dir(tmp_path)
    lex = V4PublicLexicon(lex_dir, verify_sha256=True)
    store = ProductIntelStore(tmp_path / "ledger_db")
    _, compiled = import_v4_bundle_to_store(store, load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR), import_vocab=False)
    pid = compiled.profile_id

    rel = compile_m2_release(
        {
            "releaseId": "rel_ledger_1",
            "declaredGroups": [
                # Case 9: Declared zero-hit group (MUST stay at hit_count=0 even with 0 members!)
                {
                    "attrCode": "color",
                    "conceptId": "color_blue",
                    "valueType": "coarse",
                }
            ],
            "approvedRules": [
                {
                    "ruleId": "r_brand_style_shared",
                    "attrCode": "bag_style",
                    "surface": "星篮",
                    "ruleKind": "nickname",
                    "brandScope": "brand_solstice",
                    "targetConceptId": "bag_style_handbag",
                }
            ],
        },
        lexicon=lex,
    )

    # Seed declared 0-hit group (Case 9)
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[], m2_release=rel, seed_declared_groups=True)
    a10_zero = _assert_a10_pass(store.db_path, pid)
    assert a10_zero["zero_zero_groups"] >= 1
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        decl_row = conn.execute(
            "SELECT hit_count, declared_in_release_id FROM pi_attr_groups WHERE profile_id = ? AND target_concept_id = 'color_blue'",
            (pid,),
        ).fetchone()
        assert decl_row is not None and decl_row[0] == 0 and decl_row[1] == "rel_ledger_1"

    # Case 1: Two aliases in the SAME group on ONE item -> alias1=1, alias2=1, group=1 (NOT 2!)
    item_two_aliases = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_two_al",
        attributes={"dial_color": {"status": "ok", "value": "黑色", "rawValue": "纯黑", "conceptId": "color_black"}},
    )
    # Attach second alias pointing to the exact same color_black group on the same item
    base_g = dict(item_two_aliases["result"]["groups"]["dial_color"])
    al2_g = {**base_g, "rawAlias": "墨黑", "normalizedAlias": "墨黑"}
    item_two_aliases["result"]["groups"]["dial_color"] = [base_g, al2_g]

    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_two_aliases], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        conn.row_factory = sqlite3.Row
        g_row = conn.execute(
            "SELECT id, hit_count FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'dial_color'",
            (pid,),
        ).fetchone()
        assert g_row is not None and g_row["hit_count"] == 1
        al_rows = conn.execute("SELECT normalized_alias, hit_count FROM pi_attr_aliases WHERE group_id = ?", (g_row["id"],)).fetchall()
        assert {r["normalized_alias"]: r["hit_count"] for r in al_rows} == {"纯黑": 1, "墨黑": 1}

    # Explicit bug detector: if group hit_count is mistakenly written as SUM(alias hit_count) = 2, A10 MUST catch it!
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        conn.execute("UPDATE pi_attr_groups SET hit_count = 2 WHERE id = ?", (g_row["id"],))
        conn.commit()
    bad_sum_a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=pid))
    assert bad_sum_a10["status"] == "fail"
    assert bad_sum_a10["drift_groups"] == 1
    # Restore exact count
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        conn.execute("UPDATE pi_attr_groups SET hit_count = 1 WHERE id = ?", (g_row["id"],))
        conn.commit()
    _assert_a10_pass(store.db_path, pid)

    # Case 2: Swap alias A ("纯黑") -> alias B ("墨黑") in the same group -> group.hit stays 1!
    item_swap_1 = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_swap",
        attributes={"dial_color": {"status": "ok", "value": "黑色", "rawValue": "纯黑", "conceptId": "color_black"}},
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_swap_1], m2_release=rel)
    item_swap_2 = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_swap",
        attributes={"dial_color": {"status": "ok", "value": "黑色", "rawValue": "墨黑", "conceptId": "color_black"}},
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_swap_2], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT hit_count FROM pi_attr_groups WHERE id = ?", (g_row["id"],)).fetchone()[0] == 2
        al_map = {
            r[0]: r[1]
            for r in conn.execute("SELECT normalized_alias, hit_count FROM pi_attr_aliases WHERE group_id = ?", (g_row["id"],)).fetchall()
        }
        assert al_map == {"纯黑": 1, "墨黑": 2}

    # Case 3 & Case 11: Duplicate submission & receipt-lost redelivery -> idempotent (0 deltas!)
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_swap_2, item_swap_2], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT hit_count FROM pi_attr_groups WHERE id = ?", (g_row["id"],)).fetchone()[0] == 2

    # Case 4: Same record_id across two different datasets (`ds_a:shared_id` vs `ds_b:shared_id`) -> distinct items!
    item_ds_a = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="shared_id_1",
        dataset="ds_a",
        attributes={"dial_color": {"status": "ok", "value": "黑色", "rawValue": "黑色", "conceptId": "color_black"}},
    )
    item_ds_b = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="shared_id_1",
        dataset="ds_b",
        attributes={"dial_color": {"status": "ok", "value": "黑色", "rawValue": "黑色", "conceptId": "color_black"}},
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_ds_a, item_ds_b], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT hit_count FROM pi_attr_groups WHERE id = ?", (g_row["id"],)).fetchone()[0] == 4

    # Case 5: Multi-value partial removal (3 functions -> 1 function; 2 dynamic 0-hit groups cleaned!)
    item_mv_full = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_mv",
        attributes={"functions": {"status": "ok", "value": ["日期显示", "计时", "月相"], "multiValue": True}},
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_mv_full], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'functions'", (pid,)).fetchone()[0] == 3

    item_mv_trim = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_mv",
        attributes={"functions": {"status": "ok", "value": ["日期显示"], "multiValue": True}},
    )
    stats_trim = commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_mv_trim], m2_release=rel)
    assert stats_trim["cleanedDynamicGroups"] == 2
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'functions'", (pid,)).fetchone()[0] == 1

    # Case 6: Brand change cascading to series (Solstice/星环 -> Aurelia/潮汐)
    item_b1 = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_brand_chg",
        attributes={
            "brand": {"status": "ok", "value": "索尔", "conceptId": "brand_solstice"},
            "series": {"status": "ok", "value": "星环系列", "conceptId": "series_solstice_starring_cn"},
        },
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_b1], m2_release=rel)
    item_b2 = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_brand_chg",
        attributes={
            "brand": {"status": "ok", "value": "奥瑞拉", "conceptId": "brand_aurelia"},
            "series": {"status": "ok", "value": "潮汐系列", "conceptId": "series_aurelia_tide"},
        },
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_b2], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        ser_rows = conn.execute(
            "SELECT scope_key, canonical_name, hit_count FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'series'",
            (pid,),
        ).fetchall()
        assert [(r[0], r[1], r[2]) for r in ser_rows] == [("brand:brand_aurelia", "潮汐系列", 1)]

    # Case 7: Category change (腕表 -> 箱包 with brand-scoped alias -> unscoped shared style group!)
    item_cat_bag = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_brand_chg",
        category="箱包",
        attributes={
            "brand": {"status": "ok", "value": "索尔", "conceptId": "brand_solstice"},
            "bag_style": {"status": "missing", "value": None},
        },
        field_texts={"title": "索尔 星篮 黑色"},
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_cat_bag], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)  # Explicitly validates brand-scoped alias -> unscoped bag_style group!
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        # Old watch series dynamic group cleaned; new bag_style active with hit_count=1
        assert conn.execute("SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'series'", (pid,)).fetchone()[0] == 0
        assert conn.execute("SELECT hit_count FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'bag_style'", (pid,)).fetchone()[0] == 1

    # Case 8: Succeed then fail -> preserves prior effective snapshot & counts, exports FAILED prediction, A10 passes!
    item_failed_after_ok = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_brand_chg",
        status="failed",
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_failed_after_ok], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    preds_db = {p["record_id"]: p for p in export_predictions_from_sqlite(store.db_path, profile_id=pid)}
    assert preds_db["rec_brand_chg"]["item_status"] == "FAILED"
    assert preds_db["rec_brand_chg"]["category"] == "FAILED"
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        assert conn.execute("SELECT hit_count FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'bag_style'", (pid,)).fetchone()[0] == 1

    # Case 10: In-chunk rollback -> error mid-chunk leaves DB completely untouched!
    before_totals = store.get_v4_group_totals(pid)
    item_rb = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_rollback",
        attributes={"case_material": {"status": "ok", "value": "904L精钢", "conceptId": "mat_steel_904l"}},
    )

    def _boom(_conn: sqlite3.Connection) -> None:
        raise RuntimeError("simulated mid-chunk disk failure")

    with pytest.raises(RuntimeError, match="simulated mid-chunk disk failure"):
        commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_rb], m2_release=rel, inject_error_hook=_boom)
    assert store.get_v4_group_totals(pid) == before_totals
    _assert_a10_pass(store.db_path, pid)

    # Verify pi_v4_group_totals matches actual pi_attr_groups counts exactly!
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        actual_tots = {
            (r[0], r[1]): r[2]
            for r in conn.execute(
                "SELECT attr_code, status, COUNT(*) FROM pi_attr_groups WHERE profile_id = ? GROUP BY attr_code, status",
                (pid,),
            ).fetchall()
        }
    mat_tots = {k: v for k, v in store.get_v4_group_totals(pid).items() if v > 0}
    assert mat_tots == actual_tots

    # Verify --export-group-index output (includes release digest, 0-hit group, and memberships)
    gi_path = tmp_path / "group_index.json"
    gi = export_v4_group_index_from_sqlite(store.db_path, profile_id=pid, out_json_path=gi_path)
    assert gi["release"]["release_id"] == "rel_ledger_1"
    assert gi["release"]["release_digest"] == rel.release_digest
    assert any(g["attr_code"] == "color" and g["hit_count"] == 0 for g in gi["groups"])
    assert len(gi["memberships"]) >= 4

    # Illegal cross-scope alias check in A10 adapter: brand_vesper alias -> brand_aurelia group MUST fail A10!
    item_ser_chk = _make_ledger_item(
        compiled=compiled,
        rel=rel,
        record_id="rec_xscope",
        attributes={
            "brand": {"status": "ok", "value": "奥瑞拉", "conceptId": "brand_aurelia"},
            "series": {"status": "ok", "value": "潮汐系列", "conceptId": "series_aurelia_tide"},
        },
    )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[item_ser_chk], m2_release=rel)
    _assert_a10_pass(store.db_path, pid)
    with closing(sqlite3.connect(str(store.db_path))) as conn:
        ser_gid = conn.execute(
            "SELECT id FROM pi_attr_groups WHERE profile_id = ? AND attr_code = 'series' LIMIT 1", (pid,)
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO pi_attr_aliases (
                id, profile_id, attr_code, scope_key, group_id, raw_alias, normalized_alias, source, hit_count, created_at
            ) VALUES ('als_bad_scope', ?, 'series', 'brand:brand_vesper', ?, '非法跨域', '非法跨域', 'test', 0, '2026-01-01T00:00:00Z')
            """,
            (pid, ser_gid),
        )
        conn.commit()
    bad_scope_a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=pid))
    assert bad_scope_a10["status"] == "fail"
    assert bad_scope_a10["material_conflict_groups"] == 1


# ------------------------------------------------------------------------------
# 7. WITHOUT ROWID Migration, Indexes, & Streaming offline_eval
# ------------------------------------------------------------------------------


def test_without_rowid_migration_and_schema_indexes(tmp_path: Path) -> None:
    # Build a legacy DB with ROWID pi_item_observations and idx_pi_obs_scope
    legacy_dir = tmp_path / "legacy_mig"
    legacy_dir.mkdir()
    db_file = legacy_dir / "product_intel.db"
    with closing(sqlite3.connect(str(db_file))) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE pi_settings (id TEXT PRIMARY KEY, config_json TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE pi_profiles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                parent_profile_id TEXT, discover_undiscovered INTEGER NOT NULL DEFAULT 1,
                ignored_discovery_keys_json TEXT NOT NULL DEFAULT '[]', version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE pi_attr_groups (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                attr_code TEXT NOT NULL, scope_key TEXT NOT NULL DEFAULT '', group_code TEXT NOT NULL,
                canonical_name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
                merged_into_group_id TEXT, embedding_json TEXT, version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE (profile_id, attr_code, scope_key, group_code)
            );
            CREATE TABLE pi_attr_aliases (
                id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                attr_code TEXT NOT NULL, scope_key TEXT NOT NULL DEFAULT '',
                group_id TEXT NOT NULL REFERENCES pi_attr_groups(id) ON DELETE CASCADE,
                raw_alias TEXT NOT NULL, normalized_alias TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
                hit_count INTEGER NOT NULL DEFAULT 1, last_hit_at TEXT, created_at TEXT NOT NULL,
                UNIQUE (profile_id, attr_code, scope_key, normalized_alias)
            );
            CREATE TABLE pi_item_observations (
                profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                item_key TEXT NOT NULL, attr_code TEXT NOT NULL, scope_key TEXT NOT NULL DEFAULT '',
                alias_id TEXT NOT NULL REFERENCES pi_attr_aliases(id) ON DELETE CASCADE,
                source TEXT NOT NULL DEFAULT 'text', updated_at TEXT NOT NULL,
                PRIMARY KEY (profile_id, item_key, attr_code, scope_key, alias_id)
            );
            CREATE INDEX idx_pi_obs_alias ON pi_item_observations (alias_id);
            CREATE INDEX idx_pi_obs_scope ON pi_item_observations (profile_id, attr_code, scope_key);

            INSERT INTO pi_profiles VALUES ('p1', 'Legacy', '', NULL, 1, '[]', 1, '2026-01-01', '2026-01-01');
            INSERT INTO pi_attr_groups VALUES ('g1', 'p1', 'color', '', 'C1', '黑色', 'active', NULL, NULL, 1, '2026-01-01', '2026-01-01');
            INSERT INTO pi_attr_aliases VALUES ('a1', 'p1', 'color', '', 'g1', '黑色', '黑色', 'manual', 1, NULL, '2026-01-01');
            INSERT INTO pi_item_observations VALUES ('p1', 'ds:1', 'color', '', 'a1', 'text', '2026-01-01');
            """
        )

    # Opening ProductIntelStore must migrate pi_item_observations -> WITHOUT ROWID & drop idx_pi_obs_scope
    ProductIntelStore(legacy_dir)
    with closing(sqlite3.connect(str(db_file))) as conn:
        obs_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='pi_item_observations'").fetchone()[0]
        assert "WITHOUT ROWID" in obs_sql.upper()
        assert conn.execute("SELECT COUNT(*) FROM pi_item_observations").fetchone()[0] == 1
        idx_names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_pi_obs_scope" not in idx_names
        assert "idx_pi_obs_alias" in idx_names
        for expected_idx in (
            "idx_pi_items_profile_item_key",
            "idx_pi_items_profile_cat_brand",
            "idx_pi_jobs_profile_status",
            "idx_pi_groups_page",
            "idx_pi_groups_page_active",
            "idx_pi_aliases_group_order",
            "idx_pi_v4_release_profile",
        ):
            assert expected_idx in idx_names


def test_streaming_offline_eval_v4_jsonl_with_m2_release_and_group_index(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "fictional_70.jsonl"
    rec_ids: list[str] = []
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for i in range(70):
            rid = f"fic_{i:03d}"
            rec_ids.append(rid)
            rec = {
                "id": rid,
                "datasetName": "xbiao_watch_products",
                "payload": {
                    "brand_name": "劳力士",
                    "case_diameter_raw": "40毫米" if i % 2 == 0 else "36毫米",
                    "case_material": "316L精钢",
                    "dial_color": "黑色" if i % 2 == 0 else "蓝色",
                    "title": f"劳力士 {'40毫米 黑色' if i % 2 == 0 else '36毫米 蓝色'} 316L精钢 F{i:04d}",
                },
            }
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # Verify chunk iterator yields 32 + 32 + 6 chunks in exact order
    chunks = list(iter_record_chunks_from_jsonl(jsonl_path, record_ids=rec_ids, chunk_size=32))
    assert [len(c) for c in chunks] == [32, 32, 6]
    assert [r["id"] for c in chunks for r in c] == rec_ids

    # Build a release JSON file using 3.0.7 lexicon
    compiled = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_stream_test")
    rel_file = tmp_path / "release.json"
    rel_file.write_text(json.dumps(rel.raw_snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    pred_out = tmp_path / "preds.jsonl"
    gi_out = tmp_path / "group_index.json"
    work_dir = tmp_path / "work"

    report = asyncio.run(
        run_offline_eval_v4(
            records_jsonl=jsonl_path,
            record_ids=rec_ids,
            mode="mock",
            m2_release_path=rel_file,
            work_dir=work_dir,
            chunk_size=32,
            concurrency=1,
            use_secondary=True,
            include_images=False,
            export_predictions_path=pred_out,
            export_group_index_path=gi_out,
            include_chunk_series=True,
        )
    )
    assert report["summary"]["totalRecords"] == 70
    assert report["summary"]["succeededRecords"] == 70
    assert report["summary"]["failedRecords"] == 0
    assert report["meta"]["m2ReleaseId"] == "rel_stream_test"
    assert len(report["chunks"]) == 3
    assert pred_out.is_file()
    assert len(pred_out.read_text(encoding="utf-8").strip().splitlines()) == 70
    assert gi_out.is_file()
    gi = json.loads(gi_out.read_text(encoding="utf-8"))
    assert gi["item_count"] == 70
    assert gi["group_count"] > 0

    # Verify A10 passes with 0 drift on the SQLite DB produced by streaming offline_eval!
    _assert_a10_pass(work_dir / "product_intel.db", report["meta"]["profileId"])
