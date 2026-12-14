"""Phase C unit & integration tests using strictly fictional/synthetic fixtures.

Covers:
1. Allowlist SHA-256 verification, ID inner-join, subset enforcement, cross-source product dedup,
   all 3 mined candidate classes (oov / scope_conflict / nickname_clue), and overwrite re-runs.
2. Strict pure-text 9B/4B vote payload generation & outbound HTTP verification on mixed text+image
   fixtures (covering attr-spec §1.2 text-only attrs and M2 §6.1(3) global pure-text rule).
3. Dual-model vote adjudication (`agree`, `disagree` on target/granularity/cross-brand/multi-target/
   protection/condition conflicts, plus separate `missing_vote`, `failed`, `abstain`, `pending`)
   and review table export.
4. Four FastAPI endpoints (`GET /review/candidates`, `POST /review/decisions`,
   `POST /review/releases`, `POST /review/releases/{id}/rollback`), decision idempotency & conflicts,
   audit trails, and maintenance window HTTP 503 pause.
5. In-place 32-item delta recomputation (including >32 items alias redirect across multiple chunks,
   previously MISSING items matched by new rules, failed-after-success preservation, and full-CPU
   rebuild equivalence with A10 = 0 drift).
6. Rollback equivalence (including items inserted between releases) against full CPU rebuild.
7. Mid-recompute crash recovery: resume publish AND rollback after chunk-1 failure, zero drift.
8. Brand-only nickname enforcement (`brand_only=true` vs global official name) and dual-slot
   style + series independent emission built via `build_m2_candidate_release`.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from backend.product_intel_routes import create_product_intel_router
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_engine import finalize_and_persist_v4_chunk
from product_intel.v4_export import result_to_prediction_record
from product_intel.v4_grouping import apply_v4_m2_grouping
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_lexicon import V4PublicLexicon
from product_intel.v4_m2_release import (
    CompiledM2Release,
    V4M2ReleaseError,
    build_base_m2_release_from_lexicon,
    compile_m2_release,
    load_m2_release,
)
from product_intel.v4_m2_release_builder import build_m2_candidate_release
from product_intel.v4_profile import (
    CompiledV4Profile,
    import_v4_bundle_to_store,
)
from product_intel.v4_review_miner import (
    AllowlistVerificationError,
    AllowlistViolationError,
    build_prescreen_context,
    compute_record_ids_sha256,
    load_and_verify_allowlist,
    mine_candidates_from_records,
    mine_candidates_from_store_items,
    prescreen_candidates_batch,
    prescreen_review_candidate,
)
import product_intel.v4_review_release as review_release
from product_intel.v4_review_release import (
    publish_review_release,
    rollback_review_release,
    submit_review_decisions,
    verify_release_equivalence_against_full_rebuild,
)
from product_intel.v4_review_vote import (
    DEFAULT_MAX_TARGET_OPTIONS,
    DEFAULT_MAX_TOKENS_9B,
    VoteJsonParseError,
    VotePayloadContaminationError,
    adjudicate_vote_pair,
    assert_pure_text_vote_payload,
    build_candidate_target_options,
    derive_candidate_context_scope,
    execute_vote_requests_jsonl,
    export_review_tables,
    generate_vote_requests,
    import_votes_to_store,
    parse_vote_response_json,
)
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10


# ----------------------------------------------------------------------
# Synthetic / Fictional Lexicon & Profile Builder (ZERO real prod data)
# ----------------------------------------------------------------------

def _preview_args(store, pid, *, release_snapshot=None, target_release_id=None):
    base = store.get_profile_maintenance_state(pid)["activeReleaseId"]
    preview = review_release.preview_review_release(
        store,
        profile_id=pid,
        mode="rollback" if target_release_id else "publish",
        base_release_id=base,
        release_snapshot=release_snapshot,
        target_release_id=target_release_id,
    )
    return dict(
        base_release_id=base,
        preview_fingerprint=preview["previewFingerprint"],
        idempotency_key=f"test-{preview['profileChangeSeq']}",
    )


def _write_synthetic_lexicon(lex_dir: Path, *, version: str = "3.0.8-synth") -> Path:
    lex_dir.mkdir(parents=True, exist_ok=True)
    concepts = {
        "version": version,
        "concepts": [
            # Categories
            {"concept_id": "cat_bag", "canonical_name": "箱包", "applicable_attrs": ["category"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "箱包", "normalized_key": "箱包"}]},
            {"concept_id": "cat_watch", "canonical_name": "腕表", "applicable_attrs": ["category"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "腕表", "normalized_key": "腕表"}]},
            {"concept_id": "cat_other", "canonical_name": "非主品类", "applicable_attrs": ["category"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "非主品类", "normalized_key": "非主品类"}]},
            # Fictional brands
            {"concept_id": "brand_alpha", "canonical_name": "星辉", "applicable_attrs": ["brand"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "星辉", "normalized_key": "星辉"}, {"surface": "Aurelia", "normalized_key": "aurelia"}]},
            {"concept_id": "brand_beta", "canonical_name": "月澜", "applicable_attrs": ["brand"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "月澜", "normalized_key": "月澜"}, {"surface": "Lunara", "normalized_key": "lunara"}]},
            {"concept_id": "brand_gamma", "canonical_name": "晨雾", "applicable_attrs": ["brand"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "晨雾", "normalized_key": "晨雾"}, {"surface": "Vespera", "normalized_key": "vespera"}]},
            # Fictional series (including equivalent CN/EN pair + brand-only nickname + official global name)
            {
                "concept_id": "series_alpha_star",
                "canonical_name": "星耀",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_alpha"],
                "requires_brand_scope": False,
                "export_global_key": True,
                "synonym_entries": [
                    {"surface": "星耀", "normalized_key": "星耀"},
                    {"surface": "星耀正式款", "normalized_key": "星耀正式款"},
                    {"surface": "星云包", "normalized_key": "星云包"},  # will be marked brand_only=true
                ],
            },
            {
                "concept_id": "series_alpha_star_en",
                "canonical_name": "Starlight",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_alpha"],
                "requires_brand_scope": False,
                "export_global_key": True,
                "synonym_entries": [{"surface": "Starlight", "normalized_key": "starlight"}],
            },
            {
                "concept_id": "series_alpha_orbit",
                "canonical_name": "轨道",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_alpha"],
                "requires_brand_scope": False,
                "export_global_key": True,
                "synonym_entries": [{"surface": "轨道", "normalized_key": "轨道"}],
            },
            {
                "concept_id": "series_beta_tide",
                "canonical_name": "潮汐",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_beta"],
                "requires_brand_scope": False,
                "export_global_key": True,
                "synonym_entries": [
                    {"surface": "潮汐", "normalized_key": "潮汐"},
                    {"surface": "月影包", "normalized_key": "月影包"},
                ],
            },
            {
                "concept_id": "series_beta_crest",
                "canonical_name": "浪尖",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_beta"],
                "requires_brand_scope": True,
                "export_global_key": False,
                "synonym_entries": [{"surface": "浪尖", "normalized_key": "浪尖"}],
            },
            # Bag styles (including cross-attr dual-slot collision surface "星篮子")
            {
                "concept_id": "bag_style_handbag",
                "canonical_name": "手提包",
                "applicable_attrs": ["bag_style"],
                "applicable_categories": ["箱包"],
                "synonym_entries": [
                    {"surface": "手提包", "normalized_key": "手提包"},
                    {"surface": "星篮子", "normalized_key": "星篮子"},
                    {"surface": "星云包", "normalized_key": "星云包"},
                ],
            },
            {
                "concept_id": "bag_style_tote",
                "canonical_name": "托特包",
                "applicable_attrs": ["bag_style"],
                "applicable_categories": ["箱包"],
                "synonym_entries": [{"surface": "托特包", "normalized_key": "托特包"}],
            },
            # Colors
            {"concept_id": "color_black", "canonical_name": "黑色", "applicable_attrs": ["color", "dial_color"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "黑色", "normalized_key": "黑色"}, {"surface": "黑", "normalized_key": "黑"}]},
            {"concept_id": "color_blue", "canonical_name": "蓝色", "applicable_attrs": ["color", "dial_color"], "applicable_categories": ["*"], "synonym_entries": [{"surface": "蓝色", "normalized_key": "蓝色"}, {"surface": "蓝", "normalized_key": "蓝"}]},
            # Specific materials with hierarchy & grade protection (精钢 <- 316L精钢)
            {
                "concept_id": "mat_steel",
                "canonical_name": "精钢",
                "applicable_attrs": ["case_material", "material"],
                "applicable_categories": ["*"],
                "synonym_entries": [{"surface": "精钢", "normalized_key": "精钢"}],
            },
            {
                "concept_id": "mat_steel_316l",
                "canonical_name": "316L精钢",
                "parent_concept_id": "mat_steel",
                "applicable_attrs": ["case_material", "material"],
                "applicable_categories": ["*"],
                "synonym_entries": [{"surface": "316L精钢", "normalized_key": "316l精钢"}],
            },
            # Grandfathered hierarchy equivalence fixture pair (like shape_rectangular -> shape_rectangle)
            {
                "concept_id": "shape_rect_a",
                "canonical_name": "长方形",
                "applicable_attrs": ["dial_shape"],
                "applicable_categories": ["腕表"],
                "synonym_entries": [{"surface": "长方形", "normalized_key": "长方形"}],
            },
            {
                "concept_id": "shape_rect_b",
                "canonical_name": "矩形",
                "parent_concept_id": "shape_rect_a",
                "applicable_attrs": ["dial_shape"],
                "applicable_categories": ["腕表"],
                "synonym_entries": [{"surface": "矩形", "normalized_key": "矩形"}],
            },
        ],
    }
    open_rules = {
        "open_attributes": {
            "model_code": {
                "eval_bucket": "A2",
                "categories": ["箱包", "腕表"],
                "evidence_policy": "text_or_structured_only",
                "validation_regex": r"^[A-Za-z0-9._/\-]{2,40}$",
                "required_units": [],
            },
            "season_year": {
                "eval_bucket": "A4",
                "categories": ["箱包"],
                "evidence_policy": "text_or_structured_only",
                "validation_regex": r"^(?:19|20)\d{2}年?$",
                "required_units": [],
            },
        }
    }
    norm_rules = {
        "normalization_algorithm": {
            "rule_id": "R9.1",
            "punct_map": {"（": "(", "）": ")", "／": "/"},
            "trad_to_simp_map": {"藍": "蓝"},
            "tm_sentinel": "U+E000",
            "test_vectors": [{"a": "Starlight", "b": "starlight", "expected_equal": True}],
        },
        "rules": [
            {"rule_id": "R3.2", "params": {"placeholders": ["未知", "暂无", "n/a", "-"]}},
            {
                "rule_id": "R2.2",
                "params": {
                    "attr_matrix": {
                        "箱包": {
                            "all": ["brand", "series", "bag_style", "color", "material", "season_year", "model_code"],
                            "image_allowed": ["bag_style", "color"],
                        },
                        "腕表": {
                            "all": ["brand", "series", "dial_color", "dial_shape", "case_material", "model_code"],
                            "image_allowed": ["dial_color", "dial_shape"],
                        },
                    }
                },
            },
        ],
    }
    eq_doc = {
        "version": version,
        "groups": [
            {
                "group_id": "EQ_SYNTH_1",
                "attr": "series",
                "brand_scope": "brand_alpha",
                "primary_id": "series_alpha_star",
                "member_ids": ["series_alpha_star", "series_alpha_star_en"],
            },
            {
                "group_id": "EQ_SYNTH_2",
                "attr": "dial_shape",
                "brand_scope": None,
                "primary_id": "shape_rect_a",
                "member_ids": ["shape_rect_a", "shape_rect_b"],
            },
        ],
    }

    (lex_dir / "concepts.json").write_text(json.dumps(concepts, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "open_value_rules.json").write_text(json.dumps(open_rules, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "normalization_and_rules.json").write_text(json.dumps(norm_rules, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "equivalence.json").write_text(json.dumps(eq_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    files_meta = {}
    for fn in ("concepts.json", "open_value_rules.json", "normalization_and_rules.json", "equivalence.json"):
        files_meta[fn] = {"sha256": hashlib.sha256((lex_dir / fn).read_bytes()).hexdigest()}
    manifest = {"version": version, "files": files_meta}
    (lex_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return lex_dir


def _build_synthetic_bundle(lex_dir: Path) -> dict[str, Any]:
    return {
        "schemaVersion": "v4.1",
        "profile": {"name": "合成阶段C测试方案", "description": "虚构夹具", "discoverUndiscovered": False},
        "globalConfig": {
            "publicLexiconPath": str(lex_dir),
            "unknownSentinels": ["", "未知", "n/a"],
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
                "datasetName": "ds_synth_a",
                "ruleId": None,
                "textFields": ["title", "category_name", "brand_name", "series_name", "alias_name", "material_name"],
                "imageFields": ["image_url"],
                "fieldContracts": {
                    "nestedMapFields": [],
                    "labeledTextFields": [],
                    "descriptiveTextFields": ["title", "alias_name"],
                    "structuredPriority": "medium",
                    "sourceCategoryTrust": "clue_only",
                    "brandFields": ["brand_name"],
                    "seriesFields": ["series_name"],
                    "modelFields": ["model"],
                },
            },
            {
                "datasetName": "ds_synth_b",
                "ruleId": None,
                "textFields": ["title", "category_name", "brand_name", "series_name", "series_other_name"],
                "imageFields": ["image_url"],
                "fieldContracts": {
                    "nestedMapFields": [],
                    "labeledTextFields": [],
                    "descriptiveTextFields": ["title"],
                    "structuredPriority": "medium",
                    "sourceCategoryTrust": "clue_only",
                    "brandFields": ["brand_name"],
                    "seriesFields": ["series_name", "series_other_name"],
                    "modelFields": ["model"],
                },
            },
        ],
        "rootAttributes": [
            {
                "code": "category",
                "label": "品类",
                "required": True,
                "valueType": "enum",
                "groupingMode": "exact_dict",
                "extractionStrategy": "standard_guided",
                "sourceFieldHints": ["category_name"],
                "groupingConfig": {"granularity": "route"},
                "parseConfig": {
                    "routeConfig": {
                        "terminalCategory": "非主品类",
                        "targetCategories": ["箱包", "腕表"],
                        "saleObjectTerms": {
                            "箱包": ["手提包", "托特包", "星篮子", "星云包", "月影包", "背包"],
                            "腕表": ["腕表", "手表"],
                        },
                        "sourceCategoryMap": {"箱包": "箱包", "腕表": "腕表"},
                    }
                },
            },
            {
                "code": "brand",
                "label": "品牌",
                "valueType": "text",
                "groupingMode": "exact_dict",
                "extractionStrategy": "standard_guided",
                "sourceFieldHints": ["brand_name"],
                "groupingConfig": {"granularity": "entity"},
            },
            {
                "code": "series",
                "label": "系列",
                "valueType": "text",
                "groupingMode": "exact_dict",
                "extractionStrategy": "standard_guided",
                "scopeAttrCodes": ["brand"],
                "sourceFieldHints": ["series_name", "series_other_name"],
                "groupingConfig": {"granularity": "entity"},
            },
            {
                "code": "color",
                "label": "颜色",
                "valueType": "text",
                "groupingMode": "exact_dict",
                "extractionStrategy": "standard_guided",
                "groupingConfig": {"granularity": "coarse"},
            },
            {
                "code": "material",
                "label": "材质",
                "valueType": "text",
                "groupingMode": "exact_dict",
                "extractionStrategy": "standard_guided",
                "sourceFieldHints": ["material_name"],
                "groupingConfig": {"granularity": "specific"},
            },
        ],
        "branches": [
            {
                "name": "箱包",
                "routeAttrCode": "category",
                "routeCanonicalName": "箱包",
                "sortOrder": 1,
                "terminal": False,
                "attributes": [
                    {
                        "code": "bag_style",
                        "label": "箱包款式",
                        "valueType": "text",
                        "groupingMode": "exact_dict",
                        "extractionStrategy": "standard_guided",
                        "groupingConfig": {"granularity": "coarse"},
                    },
                    {
                        "code": "season_year",
                        "label": "年份",
                        "valueType": "text",
                        "groupingMode": "none",
                        "extractionStrategy": "raw_only",
                        "groupingConfig": {"granularity": "measure"},
                        "parseConfig": {"measureKind": "pattern"},
                    },
                ],
            },
            {
                "name": "腕表",
                "routeAttrCode": "category",
                "routeCanonicalName": "腕表",
                "sortOrder": 2,
                "terminal": False,
                "attributes": [
                    {
                        "code": "dial_color",
                        "label": "表盘颜色",
                        "valueType": "text",
                        "groupingMode": "exact_dict",
                        "extractionStrategy": "standard_guided",
                        "groupingConfig": {"granularity": "coarse"},
                    },
                    {
                        "code": "dial_shape",
                        "label": "表盘形状",
                        "valueType": "text",
                        "groupingMode": "exact_dict",
                        "extractionStrategy": "standard_guided",
                        "groupingConfig": {"granularity": "coarse"},
                    },
                    {
                        "code": "case_material",
                        "label": "表壳材质",
                        "valueType": "text",
                        "groupingMode": "exact_dict",
                        "extractionStrategy": "standard_guided",
                        "groupingConfig": {"granularity": "specific"},
                    },
                ],
            },
            {
                "name": "非主品类",
                "routeAttrCode": "category",
                "routeCanonicalName": "非主品类",
                "sortOrder": 99,
                "terminal": True,
                "attributes": [],
            },
        ],
        "vocabGroups": [],
    }


def _setup_synth_env(tmp_path: Path) -> tuple[ProductIntelStore, dict[str, Any], CompiledV4Profile, Path]:
    lex_dir = _write_synthetic_lexicon(tmp_path / "synth_lex")
    store = ProductIntelStore(tmp_path / "pi_store")
    bundle = _build_synthetic_bundle(lex_dir)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    return store, profile, compiled, lex_dir


def _make_item_entry(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    record_id: str,
    category: str,
    attributes: dict[str, Any],
    field_texts: dict[str, str],
    oov_evidences: list[dict[str, Any]] | None = None,
    dataset: str = "ds_synth_a",
    images: list[str] | None = None,
) -> dict[str, Any]:
    br = compiled.branches_by_category[category]
    base_res = {
        "recordId": record_id,
        "sourceDataset": dataset,
        "status": "ok",
        "category": category,
        "attributes": attributes,
        "groups": {},
        "oovEvidences": list(oov_evidences or []),
        "matchedNodePath": [
            {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
            {"nodeId": br.node_id, "name": br.name, "depth": 1},
        ],
        "calls": {"calls9bText": 0, "calls9bVisual": 0, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
        "spanStats": {"checked": len(attributes), "directHit": len(attributes), "fallbackHit": 0, "rejected": 0, "byAttr": {}},
        "contentHash": f"ch_{record_id}",
        "latencyMs": 0.5,
        "trace": {"engine": "v4", "route": {"method": "cpu", "category": category}, "extract": {}},
    }
    grouped = apply_v4_m2_grouping(
        compiled=compiled,
        m2_release=m2_release,
        item_result=base_res,
        field_texts=field_texts,
        binding=compiled.bindings_by_dataset.get(dataset),
    )
    return {
        "result": grouped,
        "fieldTexts": field_texts,
        "images": list(images or []),
        "sourceRevision": "rev_1",
    }


def _make_test_app(store: ProductIntelStore) -> FastAPI:
    svc = ProductIntelService(store.data_dir)
    svc.store = store
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    return app


# ----------------------------------------------------------------------
# Test 1: Allowlist-strict candidate mining (3 classes + cross-source dedup + overwrite)
# ----------------------------------------------------------------------

def test_phase_c_miner_strict_allowlist_three_classes_and_overwrite(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    base_rel = compile_m2_release(
        {
            "releaseId": "rel_mine_base",
            "lexiconDir": str(lex_dir),
            "equivalenceTablePath": str(lex_dir / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "brandOnlySurfaces": [
                {"attrCode": "series", "surface": "星云包", "brandScope": "brand_alpha", "targetConceptId": "series_alpha_star"}
            ],
            "crossAttrCollisions": [
                {"concept_id": "bag_style_handbag", "applicable_attrs": ["bag_style"], "canonical_name": "手提包", "surface": "星篮子"}
            ],
            "approvedRules": [],
            "declaredGroups": [],
        },
        profile=compiled,
    )

    allowed_ids = ["rec_allow_1", "rec_allow_2", "rec_allow_3", "rec_allow_4", "rec_allow_5"]
    allow_doc = {
        "schema_version": "allowed-ids-v1",
        "source_snapshot": {"database": "synth.emitted_records", "high_watermark_emitted_at": "2026-12-14T00:00:00Z"},
        "allowed_count": len(allowed_ids),
        "sha256": compute_record_ids_sha256(allowed_ids),
        "record_ids": allowed_ids,
    }
    allow_path = tmp_path / "allowed_ids.json"
    allow_path.write_text(json.dumps(allow_doc, ensure_ascii=False), encoding="utf-8")

    # Tampered SHA-256 MUST fail verification immediately
    bad_path = tmp_path / "bad_allow.json"
    bad_path.write_text(json.dumps({**allow_doc, "sha256": "0" * 64}), encoding="utf-8")
    with pytest.raises(AllowlistVerificationError):
        load_and_verify_allowlist(bad_path)

    allowlist = load_and_verify_allowlist(allow_path, expected_sha256=allow_doc["sha256"])

    # Mix allowed records AND forbidden sealed/non-allowed records
    records = [
        # Allowed 1 & 2 share std_sku_id='SKU-100' -> cross-source dedup MUST count as 1 distinct product!
        {
            "id": "rec_allow_1",
            "datasetName": "ds_synth_a",
            "payload": {
                "std_sku_id": "SKU-100",
                "title": "星辉 星篮子 手提包 黑色",
                "category_name": "箱包",
                "brand_name": "星辉",
                "material_name": "太空软皮",  # OOV grounded material
                "image_url": "https://img.example.invalid/allow1.jpg",
            },
        },
        {
            "id": "rec_allow_2",
            "datasetName": "ds_synth_b",
            "payload": {
                "mapped_standard_sku_id": "SKU-100",
                "title": "星辉 星篮子 手提包",
                "category_name": "箱包",
                "brand_name": "星辉",
                "material_name": "太空软皮",
                "image_url": "https://img.example.invalid/allow2.jpg",
            },
        },
        # Allowed 3: distinct product with same OOV material & nickname clue
        {
            "id": "rec_allow_3",
            "datasetName": "ds_synth_a",
            "payload": {
                "title": "星辉 星篮子 手提包 蓝色",
                "category_name": "箱包",
                "brand_name": "星辉",
                "material_name": "太空软皮",
                "image_url": "https://img.example.invalid/allow3.jpg",
            },
        },
        # Allowed 4: scope conflict (brand_beta item with brand_alpha's series '星耀' in series_name)
        {
            "id": "rec_allow_4",
            "datasetName": "ds_synth_a",
            "payload": {
                "title": "月澜 手提包",
                "category_name": "箱包",
                "brand_name": "月澜",
                "series_name": "星耀",
                "image_url": "https://img.example.invalid/allow4.jpg",
            },
        },
        # Allowed 5: alias_name nickname clue
        {
            "id": "rec_allow_5",
            "datasetName": "ds_synth_a",
            "payload": {
                "title": "月澜 手提包",
                "category_name": "箱包",
                "brand_name": "月澜",
                "alias_name": "极光小包",
                "image_url": "https://img.example.invalid/allow5.jpg",
            },
        },
        # FORBIDDEN record NOT in allowlist (must NEVER enter candidates or samples!)
        {
            "id": "rec_SEALED_FORBIDDEN",
            "datasetName": "ds_synth_a",
            "payload": {
                "title": "星辉 泄密禁词包 手提包",
                "category_name": "箱包",
                "brand_name": "星辉",
                "alias_name": "泄密禁词包",
                "material_name": "绝密材质",
            },
        },
    ]

    # Strict foreign reject raises AllowlistViolationError
    with pytest.raises(AllowlistViolationError):
        mine_candidates_from_records(
            store,
            compiled=compiled,
            allowlist=allowlist,
            records=records,
            batch_id="batch_strict_fail",
            m2_release=base_rel,
            strict_reject_foreign=True,
        )

    # Normal allowlist inner-join filters out forbidden record cleanly
    rep = mine_candidates_from_records(
        store,
        compiled=compiled,
        allowlist=allowlist,
        records=records,
        batch_id="batch_c_1",
        m2_release=base_rel,
    )
    assert rep["stageCounts"]["subsetVerified"] is True
    assert rep["stageCounts"]["fetchedRecords"] == 5
    assert rep["stageCounts"]["skippedOutsideAllowlist"] == 1
    assert rep["allowlistSha256"] == allow_doc["sha256"]
    assert rep["sourceVersion"] == "2026-12-14T00:00:00Z"

    cands = store.list_review_candidates(profile_id=profile["id"], batch_id="batch_c_1", limit=100)["candidates"]
    surfaces = {(c["attrCode"], c["brandScope"], c["normalizedSurface"]): c for c in cands}

    # Forbidden surface MUST NOT exist anywhere
    assert all("绝密材质" not in c["normalizedSurface"] and "泄密禁词包" not in c["normalizedSurface"] for c in cands)
    for c in cands:
        for samp in c["representativeSamples"]:
            assert samp["sourceRecordId"] in allowlist.id_set

    # Cross-source dedup: rec_allow_1 + rec_allow_2 share SKU-100 + rec_allow_3 => distinctItemCount == 2 (NOT 3!)
    assert ("series", "brand_alpha", "星篮子") in surfaces
    c_nick = surfaces[("series", "brand_alpha", "星篮子")]
    assert c_nick["candidateKind"] == "nickname_clue"
    assert c_nick["distinctItemCount"] == 2
    assert len(c_nick["representativeSamples"]) == 2
    assert c_nick["representativeSamples"][0]["imageRefs"]  # image ref preserved for M2.5 human review

    # Scope conflict mined
    assert ("series", "brand_beta", "星耀") in surfaces
    assert surfaces[("series", "brand_beta", "星耀")]["candidateKind"] == "scope_conflict"

    # Dedicated alias_name clue mined
    assert ("series", "brand_beta", "极光小包") in surfaces
    assert surfaces[("series", "brand_beta", "极光小包")]["candidateKind"] == "nickname_clue"

    # Grounded OOV mined
    assert ("material", "", "太空软皮") in surfaces
    assert surfaces[("material", "", "太空软皮")]["candidateKind"] == "oov"
    assert surfaces[("material", "", "太空软皮")]["distinctItemCount"] == 2

    # Re-running the SAME batch_id MUST overwrite (not accumulate counts!)
    rep2 = mine_candidates_from_records(
        store,
        compiled=compiled,
        allowlist=allowlist,
        records=records,
        batch_id="batch_c_1",
        m2_release=base_rel,
    )
    cands2 = store.list_review_candidates(profile_id=profile["id"], batch_id="batch_c_1", limit=100)["candidates"]
    s2 = {(c["attrCode"], c["brandScope"], c["normalizedSurface"]): c for c in cands2}
    assert s2[("series", "brand_alpha", "星篮子")]["distinctItemCount"] == 2
    assert rep2["stageCounts"]["persistedCandidates"] == rep["stageCounts"]["persistedCandidates"]

    # Also verify SQLite pi_items allowlist inner-join mining skips non-allowed rows
    e_ok = _make_item_entry(
        compiled=compiled,
        m2_release=base_rel,
        record_id="rec_allow_1",
        category="箱包",
        attributes={"brand": {"code": "brand", "status": "ok", "value": "星辉", "conceptId": "brand_alpha"}},
        field_texts={"title": "星辉 星篮子 手提包"},
        oov_evidences=[{"attrCode": "material", "rawValue": "星光革", "normalizedSurface": "星光革", "span": "星光革", "sourceField": "title"}],
    )
    e_forbid = _make_item_entry(
        compiled=compiled,
        m2_release=base_rel,
        record_id="rec_NOT_ALLOWED_SQL",
        category="箱包",
        attributes={"brand": {"code": "brand", "status": "ok", "value": "星辉", "conceptId": "brand_alpha"}},
        field_texts={"title": "星辉 秘密皮"},
        oov_evidences=[{"attrCode": "material", "rawValue": "秘密皮", "normalizedSurface": "秘密皮", "span": "秘密皮", "sourceField": "title"}],
    )
    commit_v4_chunk(store, profile_id=profile["id"], profile_version=1, items=[e_ok, e_forbid], m2_release=base_rel)
    rep_sql = mine_candidates_from_store_items(
        store, compiled=compiled, allowlist=allowlist, batch_id="batch_sql_1", m2_release=base_rel
    )
    assert rep_sql["stageCounts"]["fetchedRecords"] == 1
    c_sql = store.list_review_candidates(profile_id=profile["id"], batch_id="batch_sql_1", limit=50)["candidates"]
    assert any(c["normalizedSurface"] == "星光革" for c in c_sql)
    assert all(c["normalizedSurface"] != "秘密皮" for c in c_sql)
    store.close()


# ----------------------------------------------------------------------
# Test 2: Pure-text outbound vote payloads on mixed text+image fixture
# ----------------------------------------------------------------------

def test_phase_c_vote_requests_strictly_pure_text_on_mixed_fixture(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_vote_pt")

    # Insert a candidate for a text-only attribute (`material` / `series`) carrying rich image/URL/OCR traps!
    now = "2026-12-14T00:00:00+00:00"
    mixed_samples = [
        {
            "itemKey": "ds_synth_a:rec_mix_1",
            "crossProductKey": "ds_synth_a:rec_mix_1",
            "sourceDataset": "ds_synth_a",
            "sourceRecordId": "rec_mix_1",
            "category": "箱包",
            "brandScope": "brand_alpha",
            "attrCode": "series",
            "candidateKind": "nickname_clue",
            "rawSurface": "星篮子",
            "sourceField": "title",
            "span": "星篮子",
            "fieldSnippets": {
                "title": "星辉 星篮子 手提包 https://evil.example.invalid/pic.jpg data:image/png;base64,AAAA 看图描述:红色",
                "image_url": "https://cdn.example.invalid/main.png",
                "ocr_text": "OCR_SECRET_TEXT",
                "visual_caption": "VISUAL_CAPTION_TEXT",
                "brand_name": "星辉",
            },
            "imageRefs": [
                "https://cdn.example.invalid/photo1.jpg",
                "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
            ],
        }
    ]
    with store._lock, closing(store._connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO pi_v4_review_candidate (
                id, profile_id, batch_id, attr_code, brand_scope, normalized_surface, raw_surface,
                candidate_kind, distinct_item_count, representative_samples_json, vote_status, review_status,
                created_at, updated_at
            ) VALUES ('cand_mix_1', ?, 'b_mix', 'series', 'brand_alpha', '星篮子', '星篮子',
                      'nickname_clue', 5, ?, 'pending', 'pending', ?, ?)
            """,
            (profile["id"], json.dumps(mixed_samples, ensure_ascii=False), now, now),
        )

    out_9b = tmp_path / "req_9b.jsonl"
    out_4b = tmp_path / "req_4b.jsonl"
    gen = generate_vote_requests(
        store,
        profile_id=profile["id"],
        m2_release=rel,
        batch_id="b_mix",
        out_9b_path=out_9b,
        out_4b_path=out_4b,
    )
    assert gen["requests9bCount"] == 1
    assert gen["requests4bCount"] == 1
    assert gen["specTextOnlyCandidateCount"] == 1

    # Intercept ACTUAL outbound HTTP payloads via httpx.MockTransport (zero GPU calls!)
    captured_bodies: list[dict[str, Any]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert_pure_text_vote_payload(body)
        captured_bodies.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "action": "approve_alias",
                                    "attr_code": "series",
                                    "brand_scope": "brand_alpha",
                                    "target_concept_id": "series_alpha_star",
                                    "rule_kind": "nickname",
                                    "applicable_categories": ["箱包"],
                                    "allowed_fields": [],
                                    "brand_only": True,
                                    "evidence_quotes": ["星篮子"],
                                    "reason": "文本明确指向星耀系列",
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    v9_out = tmp_path / "votes_9b.jsonl"
    v4_out = tmp_path / "votes_4b.jsonl"
    r9 = asyncio.run(
        execute_vote_requests_jsonl(
            requests_path=out_9b,
            out_votes_path=v9_out,
            base_url="http://mock-9b.local/v1",
            transport=transport,
        )
    )
    r4 = asyncio.run(
        execute_vote_requests_jsonl(
            requests_path=out_4b,
            out_votes_path=v4_out,
            base_url="http://mock-4b.local/v1",
            transport=transport,
        )
    )
    assert r9["okCount"] == 1 and r4["okCount"] == 1
    assert len(captured_bodies) == 2

    # Inspect actual serialized HTTP bodies for ZERO image/URL/base64/OCR/visual leakage
    for body in captured_bodies:
        raw_str = json.dumps(body, ensure_ascii=False)
        assert "http://" not in raw_str and "https://" not in raw_str
        assert "data:image" not in raw_str
        assert "image_url" not in raw_str
        assert "imageRefs" not in raw_str
        assert "OCR_SECRET_TEXT" not in raw_str
        assert "VISUAL_CAPTION_TEXT" not in raw_str
        assert "看图描述" not in raw_str
        for msg in body["messages"]:
            assert isinstance(msg["content"], str)

    # Confirm validator rejects contaminated payloads directly
    with pytest.raises(VotePayloadContaminationError):
        assert_pure_text_vote_payload(
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://a/b.jpg"}}]}]}
        )
    with pytest.raises(VotePayloadContaminationError):
        assert_pure_text_vote_payload(
            {"messages": [{"role": "user", "content": "参考图片 https://cdn.example/a.png"}]}
        )
    with pytest.raises(VotePayloadContaminationError):
        assert_pure_text_vote_payload(
            {"messages": [{"role": "user", "content": "data:image/png;base64,iVBORw0KGgo="}]}
        )
    store.close()


# ----------------------------------------------------------------------
# Test 3: Agree, Disagree, Missing, Failed, Abstain adjudication & review export
# ----------------------------------------------------------------------

def test_phase_c_vote_adjudication_all_statuses_and_export(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    rel = compile_m2_release(
        {
            "releaseId": "rel_adj_1",
            "lexiconDir": str(lex_dir),
            "equivalenceTablePath": str(lex_dir / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "approvedRules": [
                {
                    "ruleId": "r_exist_multi",
                    "attrCode": "series",
                    "surface": "已占用词",
                    "brandScope": "brand_alpha",
                    "targetConceptId": "series_alpha_orbit",
                    "ruleKind": "nickname",
                }
            ],
            "declaredGroups": [],
        },
        profile=compiled,
    )

    def _v(
        action: str = "approve_alias",
        attr: str = "series",
        brand: str = "brand_alpha",
        target: str | None = "series_alpha_star",
        cats: list[str] | None = None,
        brand_only: bool = True,
        status: str = "ok",
        has_image: bool = False,
    ) -> dict[str, Any]:
        if status != "ok":
            return {"status": status, "errorType": "timeout", "vote": None, "hasImage": has_image}
        return {
            "status": "ok",
            "hasImage": has_image,
            "vote": {
                "action": action,
                "attr_code": attr,
                "brand_scope": brand,
                "target_concept_id": target,
                "rule_kind": "nickname",
                "applicable_categories": cats or [],
                "allowed_fields": [],
                "brand_only": brand_only,
                "evidence_quotes": ["原文"],
                "reason": "理由",
            },
        }

    now = "2026-12-14T00:00:00+00:00"
    cand_defs = [
        ("c_agree_eq", "series", "brand_alpha", "星篮子", "星篮子", 20),
        ("c_dis_target", "series", "brand_alpha", "分歧词", "分歧词", 15),
        ("c_dis_gran", "material", "", "金属合金", "金属合金", 12),
        ("c_dis_prot", "material", "", "904L精钢", "904L精钢", 11),
        ("c_dis_xbrand", "series", "", "无牌俗称", "无牌俗称", 10),
        ("c_dis_multitarget", "series", "brand_alpha", "已占用词", "已占用词", 9),
        ("c_missing", "series", "brand_alpha", "缺票词", "缺票词", 8),
        ("c_failed_img", "series", "brand_alpha", "带图废票", "带图废票", 7),
        ("c_abstain", "series", "brand_alpha", "弃权词", "弃权词", 6),
        ("c_pending", "series", "brand_alpha", "未投词", "未投词", 5),
    ]
    with store._lock, closing(store._connect()) as conn, conn:
        for cid, ac, bs, ns, rs, cnt in cand_defs:
            conn.execute(
                """
                INSERT INTO pi_v4_review_candidate (
                    id, profile_id, batch_id, attr_code, brand_scope, normalized_surface, raw_surface,
                    candidate_kind, distinct_item_count, representative_samples_json, vote_status, review_status,
                    created_at, updated_at
                ) VALUES (?, ?, 'b_adj', ?, ?, ?, ?, 'oov', ?, '[]', 'pending', 'pending', ?, ?)
                """,
                (cid, profile["id"], ac, bs, ns, rs, cnt, now, now),
            )

    votes_9b = [
        # Agree across equivalence (9B picks series_alpha_star_en, 4B picks series_alpha_star -> same rep!)
        {"candidateId": "c_agree_eq", **_v(target="series_alpha_star_en")},
        # Disagree on target
        {"candidateId": "c_dis_target", **_v(target="series_alpha_star")},
        # Disagree on granularity (mat_steel vs mat_steel_316l)
        {"candidateId": "c_dis_gran", **_v(attr="material", brand="", target="mat_steel", brand_only=False)},
        # Both agree on 904L精钢 -> mat_steel, MUST be forced to disagree by protection guard!
        {"candidateId": "c_dis_prot", **_v(attr="material", brand="", target="mat_steel", brand_only=False)},
        # Both agree on series without brand_scope -> forced to disagree (cross_brand_confusion)
        {"candidateId": "c_dis_xbrand", **_v(attr="series", brand="", target="series_alpha_star", brand_only=False)},
        # Both agree on target different from existing rule on same brand -> forced to disagree (same_brand_multi_target)
        {"candidateId": "c_dis_multitarget", **_v(attr="series", brand="brand_alpha", target="series_alpha_star")},
        # Only 9B voted -> missing_vote
        {"candidateId": "c_missing", **_v(target="series_alpha_star")},
        # Contaminated image vote -> failed
        {"candidateId": "c_failed_img", **_v(target="series_alpha_star", has_image=True)},
        # Abstain
        {"candidateId": "c_abstain", **_v(action="abstain", target=None)},
    ]
    votes_4b = [
        {"candidateId": "c_agree_eq", **_v(target="series_alpha_star")},
        {"candidateId": "c_dis_target", **_v(target="series_alpha_orbit")},
        {"candidateId": "c_dis_gran", **_v(attr="material", brand="", target="mat_steel_316l", brand_only=False)},
        {"candidateId": "c_dis_prot", **_v(attr="material", brand="", target="mat_steel", brand_only=False)},
        {"candidateId": "c_dis_xbrand", **_v(attr="series", brand="", target="series_alpha_star", brand_only=False)},
        {"candidateId": "c_dis_multitarget", **_v(attr="series", brand="brand_alpha", target="series_alpha_star")},
        {"candidateId": "c_failed_img", **_v(target="series_alpha_star")},
        {"candidateId": "c_abstain", **_v(target="series_alpha_star")},
    ]

    imp = import_votes_to_store(
        store,
        profile_id=profile["id"],
        m2_release=rel,
        compiled=compiled,
        votes_9b=votes_9b,
        votes_4b=votes_4b,
    )
    assert imp["updatedCount"] == 9
    assert imp["byVoteStatus"]["agree"] == 1
    assert imp["byVoteStatus"]["disagree"] == 5
    assert imp["byVoteStatus"]["missing_vote"] == 1
    assert imp["byVoteStatus"]["failed"] == 1
    assert imp["byVoteStatus"]["abstain"] == 1

    # Verify detailed reasons
    c_gran = store.get_review_candidate("c_dis_gran")
    assert c_gran is not None and any("granularity_mismatch" in r for r in c_gran["voteDetail"]["reasons"])
    c_prot = store.get_review_candidate("c_dis_prot")
    assert c_prot is not None and any("protection_conflict" in r for r in c_prot["voteDetail"]["reasons"])
    c_xb = store.get_review_candidate("c_dis_xbrand")
    assert c_xb is not None and any("cross_brand_confusion" in r for r in c_xb["voteDetail"]["reasons"])
    c_mt = store.get_review_candidate("c_dis_multitarget")
    assert c_mt is not None and any("same_brand_multi_target" in r for r in c_mt["voteDetail"]["reasons"])
    c_ag = store.get_review_candidate("c_agree_eq")
    assert c_ag is not None and c_ag["suggestedTargetConceptId"] == "series_alpha_star"
    assert c_ag["reviewStatus"] == "pending"  # Model agreement still requires human approval!

    # Export review tables (JSON + Markdown)
    out_j = tmp_path / "review_table.json"
    out_m = tmp_path / "review_table.md"
    exp = export_review_tables(
        store,
        profile_id=profile["id"],
        batch_id="b_adj",
        out_json_path=out_j,
        out_md_path=out_m,
    )
    assert exp["agreeCount"] == 1
    assert exp["disagreeCount"] == 5
    assert exp["otherCount"] == 4
    assert out_j.is_file() and out_m.is_file()
    md_text = out_m.read_text(encoding="utf-8")
    assert "c_agree_eq" in md_text and "c_dis_prot" in md_text
    store.close()


# ----------------------------------------------------------------------
# Test 4, 5, 6: Four FastAPI endpoints, decision idempotency & conflicts,
#               >32-item delta publish (incl. prior MISSING), rollback & full-rebuild equivalence
# ----------------------------------------------------------------------

def test_phase_c_fastapi_four_actions_idempotency_publish_rollback_and_equivalence(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]

    # Initial Release R1: has a declared 0-hit group AND rule redirecting "旧别名" -> series_alpha_orbit
    rel_r1 = compile_m2_release(
        {
            "releaseId": "rel_r1",
            "lexiconDir": str(lex_dir),
            "equivalenceTablePath": str(lex_dir / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "approvedRules": [
                {
                    "ruleId": "r1_redirect",
                    "attrCode": "series",
                    "surface": "旧别名",
                    "brandScope": "brand_alpha",
                    "targetConceptId": "series_alpha_orbit",
                    "ruleKind": "nickname",
                }
            ],
            "declaredGroups": [
                {"attrCode": "color", "conceptId": "color_blue", "valueType": "coarse"},
            ],
        },
        profile=compiled,
    )

    # Seed 45 items (> 32 items across 2 chunks!):
    # - 36 items with "旧别名" (currently hitting series_alpha_orbit via r1_redirect)
    # - 9 items with "星篮子" where M1 had series=MISSING (only bag_style=手提包)
    items_r1: list[dict[str, Any]] = []
    for i in range(36):
        items_r1.append(
            _make_item_entry(
                compiled=compiled,
                m2_release=rel_r1,
                record_id=f"rec_redir_{i:02d}",
                category="箱包",
                attributes={
                    "brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"},
                    "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "手提包", "conceptId": "bag_style_handbag"},
                },
                field_texts={"title": f"星辉 旧别名 手提包 #{i}", "brand_name": "星辉"},
            )
        )
    for i in range(9):
        items_r1.append(
            _make_item_entry(
                compiled=compiled,
                m2_release=rel_r1,
                record_id=f"rec_miss_{i:02d}",
                category="箱包",
                attributes={
                    "brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"},
                    "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星篮子", "conceptId": "bag_style_handbag"},
                    "series": {"code": "series", "status": "missing", "value": None, "rawValue": None},
                },
                field_texts={"title": f"星辉 星篮子 #{i}", "brand_name": "星辉"},
            )
        )

    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=items_r1, m2_release=rel_r1, seed_declared_groups=True)

    # Also record a failed-after-success attempt on rec_miss_00 to verify preservation across recomputation
    failed_entry = {
        "result": {
            "recordId": "rec_miss_00",
            "sourceDataset": "ds_synth_a",
            "status": "failed",
            "category": "FAILED",
            "attributes": {},
            "groups": {},
            "failedStep": "text_extract",
            "errorType": "timeout",
            "errorMessage": "simulated upstream timeout",
            "contentHash": "ch_fail",
        },
        "fieldTexts": {"title": "星辉 星篮子 #0"},
        "images": [],
    }
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[failed_entry], m2_release=rel_r1)

    # Insert 3 candidates:
    # 1. "星篮子" -> will be approved to series_alpha_star (hits the 9 previously MISSING items!)
    # 2. "旧别名" -> will be redirected (assigned) from series_alpha_orbit to series_alpha_star (>32 items across 2 chunks!)
    # 3. "噪声词" -> will be rejected
    now = "2026-12-14T00:00:00+00:00"
    with store._lock, closing(store._connect()) as conn, conn:
        for cid, surf, cnt, sugg in (
            ("cand_new_miss", "星篮子", 9, "series_alpha_star"),
            ("cand_redir_36", "旧别名", 36, "series_alpha_star"),
            ("cand_reject_1", "噪声词", 3, None),
        ):
            conn.execute(
                """
                INSERT INTO pi_v4_review_candidate (
                    id, profile_id, batch_id, attr_code, brand_scope, normalized_surface, raw_surface,
                    candidate_kind, distinct_item_count, representative_samples_json,
                    suggested_target_concept_id, vote_status, review_status, created_at, updated_at
                ) VALUES (?, ?, 'b_api', 'series', 'brand_alpha', ?, ?, 'nickname_clue', ?, '[]', ?, 'agree', 'pending', ?, ?)
                """,
                (cid, pid, surf, surf, cnt, sugg, now, now),
            )

    app = _make_test_app(store)

    async def _run_api_flow() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            client.headers["X-Product-Hub-CSRF"] = (await client.get("/desktop/product-intel/csrf-token")).json()["csrfToken"]
            # 1. GET /review/candidates sorted by distinctItemCount DESC, id ASC
            r_list = await client.get(f"/desktop/product-intel/review/candidates?profileId={pid}&batchId=b_api")
            assert r_list.status_code == 200
            body_list = r_list.json()
            assert body_list["total"] == 3
            assert [c["id"] for c in body_list["candidates"]] == ["cand_redir_36", "cand_new_miss", "cand_reject_1"]

            # 2. POST /review/decisions: approve/assign with idempotency key
            dec_payload = {
                "profileId": pid,
                "candidateIds": ["cand_new_miss", "cand_redir_36"],
                "action": "assign",
                "targetConceptId": "series_alpha_star",
                "ruleKind": "nickname",
                "baseReleaseId": "rel_r1",
                "expectedRowVersions": {'cand_new_miss': 1, 'cand_redir_36': 1},
                "reason": "批量核准星辉俗称",
                "idempotencyKey": "idem_dec_001",
            }
            r_dec1 = await client.post("/desktop/product-intel/review/decisions", json=dec_payload)
            assert r_dec1.status_code == 200
            d1 = r_dec1.json()
            assert d1["processedCount"] == 2
            assert d1["updatedCount"] == 2
            assert d1["idempotentReplay"] is False

            # Replay exact same idempotencyKey -> 200 with idempotentReplay=True, zero duplicate pi_jobs!
            r_dec_rep = await client.post("/desktop/product-intel/review/decisions", json=dec_payload)
            assert r_dec_rep.status_code == 200
            assert r_dec_rep.json()["idempotentReplay"] is True
            assert r_dec_rep.json()["jobId"] == d1["jobId"]

            # Reuse same idempotencyKey with DIFFERENT payload -> 409 Conflict!
            r_dec_conflict = await client.post(
                "/desktop/product-intel/review/decisions",
                json={**dec_payload, "targetConceptId": "series_alpha_orbit"},
            )
            assert r_dec_conflict.status_code == 409

            # Stale baseReleaseId -> 409 Conflict!
            r_stale = await client.post(
                "/desktop/product-intel/review/decisions",
                json={
                    "profileId": pid,
                    "candidateIds": ["cand_reject_1"],
                    "action": "reject",
                    "baseReleaseId": "rel_stale_999",
                    "expectedRowVersions": {'cand_reject_1': 1},
                    "reason": "测试过时版本",
                    "idempotencyKey": "idem_dec_stale",
                },
            )
            assert r_stale.status_code == 409

            # Reject cand_reject_1
            r_rej = await client.post(
                "/desktop/product-intel/review/decisions",
                json={
                    "profileId": pid,
                    "candidateIds": ["cand_reject_1"],
                    "action": "reject",
                    "baseReleaseId": "rel_r1",
                    "expectedRowVersions": {'cand_reject_1': 1},
                    "reason": "噪声词驳回",
                    "idempotencyKey": "idem_dec_rej",
                },
            )
            assert r_rej.status_code == 200

            # 3. POST /review/releases -> freeze R2 and run 32-item delta recompute in place
            preview = await client.post("/desktop/product-intel/review/releases/preview", json={
                "profileId":pid, "mode":"publish", "baseReleaseId":"rel_r1", "targetReleaseId":"rel_r2"})
            assert preview.status_code == 200, preview.text
            r_pub = await client.post(
                "/desktop/product-intel/review/releases",
                json={
                    "profileId": pid,
                    "baseReleaseId": "rel_r1",
                    "releaseId": "rel_r2",
                    "idempotencyKey": "idem_pub", "asyncExecution": False,
                    "previewFingerprint": preview.json()["previewFingerprint"],
                    "reason": "发布R2俗称规则",
                    "maxChunkSize": 32,
                },
            )
            assert r_pub.status_code == 200, r_pub.text
            pub_res = r_pub.json()
            assert pub_res["fromReleaseId"] == "rel_r1"
            assert pub_res["toReleaseId"] == "rel_r2"
            assert pub_res["affectedItems"] == 45
            assert pub_res["actuallyChangedItems"] == 45
            assert pub_res["chunksProcessed"] == 2  # 32 + 13
            assert pub_res["audit"]["driftGroups"] == 0
            assert pub_res["audit"]["conflictGroups"] == 0

            # Published candidates now have decidedReleaseId == 'rel_r2' and cannot be mutated (409)
            r_mut = await client.post(
                "/desktop/product-intel/review/decisions",
                json={
                    "profileId": pid,
                    "candidateIds": ["cand_new_miss"],
                    "action": "reject",
                    "expectedRowVersions": {'cand_new_miss': 1},
                    "reason": "试图篡改已发布决定",
                    "idempotencyKey": "idem_mut_pub",
                },
            )
            assert r_mut.status_code == 409

            # Verify R2 equivalence against full CPU rebuild at same watermark (A10 = 0!)
            rel_r2 = load_m2_release(store.get_v4_release("rel_r2")["snapshot"], profile=compiled)
            eq_r2 = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r2)
            assert eq_r2["equivalent"] is True, eq_r2["diffs"]
            assert eq_r2["a10Incremental"]["drift_groups"] == 0

            # Verify all 45 items now belong to series_alpha_star (hit_count == 45) & old series_alpha_orbit cleaned!
            groups_r2 = store.list_groups(profile_id=pid, attr_code="series")
            assert len(groups_r2) == 1
            assert groups_r2[0]["canonicalName"] == "星耀"
            assert groups_r2[0]["hitCount"] == 45

            # Verify failed-after-success last_attempt_status was preserved on rec_miss_00
            with closing(store._open_readonly_conn()) as rconn:
                m0_row = rconn.execute(
                    "SELECT last_attempt_status, last_attempt_error FROM pi_items WHERE profile_id = ? AND source_record_id = 'rec_miss_00'",
                    (pid,),
                ).fetchone()
                assert m0_row is not None and m0_row["last_attempt_status"] == "failed"

            # Insert 2 NEW items BETWEEN R2 and rollback (Design §6.3 requirement!)
            new_between = [
                _make_item_entry(
                    compiled=compiled,
                    m2_release=rel_r2,
                    record_id="rec_between_star",
                    category="箱包",
                    attributes={"brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"}},
                    field_texts={"title": "星辉 星篮子 新款", "brand_name": "星辉"},
                ),
                _make_item_entry(
                    compiled=compiled,
                    m2_release=rel_r2,
                    record_id="rec_between_redir",
                    category="箱包",
                    attributes={"brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"}},
                    field_texts={"title": "星辉 旧别名 新款", "brand_name": "星辉"},
                ),
            ]
            commit_v4_chunk(store, profile_id=pid, profile_version=1, items=new_between, m2_release=rel_r2)

            # 4. POST /review/releases/rel_r1/rollback -> reverse delta recompute back to R1!
            preview = await client.post("/desktop/product-intel/review/releases/preview", json={
                "profileId":pid, "mode":"rollback", "baseReleaseId":"rel_r2", "targetReleaseId":"rel_r1"})
            assert preview.status_code == 200, preview.text
            r_rb = await client.post(
                "/desktop/product-intel/review/releases/rel_r1/rollback",
                json={
                    "profileId": pid,
                    "baseReleaseId":"rel_r2", "idempotencyKey": "idem_rb", "asyncExecution": False,
                    "previewFingerprint": preview.json()["previewFingerprint"],
                    "reason": "回滚验证旧版等价",
                    "maxChunkSize": 32,
                },
            )
            assert r_rb.status_code == 200, r_rb.text
            rb_res = r_rb.json()
            assert rb_res["fromReleaseId"] == "rel_r2"
            assert rb_res["toReleaseId"] == "rel_r1"
            assert rb_res["affectedItems"] == 47
            assert rb_res["audit"]["driftGroups"] == 0

            # Verify rollback DB is 100% IDENTICAL to a full CPU rebuild on R1 with all 47 items!
            eq_rb = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r1)
            assert eq_rb["equivalent"] is True, eq_rb["diffs"]
            assert eq_rb["a10Incremental"]["drift_groups"] == 0
            assert eq_rb["a10FullRebuild"]["drift_groups"] == 0

            # Under R1: 37 "旧别名" items -> series_alpha_orbit (hit_count == 37), 10 "星篮子" items -> series=MISSING!
            groups_rb = store.list_groups(profile_id=pid, attr_code="series")
            assert len(groups_rb) == 1
            assert groups_rb[0]["canonicalName"] == "轨道"
            assert groups_rb[0]["hitCount"] == 37

            # Historical R2 release AND original candidate decisions are preserved!
            assert store.get_v4_release("rel_r2") is not None
            assert store.get_review_candidate("cand_new_miss")["reviewStatus"] == "approved"
            assert store.get_review_candidate("cand_new_miss")["decidedReleaseId"] == "rel_r2"

            # Verify audit jobs exist with operator, reason, from/to releases
            jobs = store.list_jobs(profile_id=pid, limit=20)
            ds_names = {j["datasetName"] for j in jobs}
            assert {"v4_review_decision", "v4_release_publish", "v4_release_rollback"}.issubset(ds_names)

    asyncio.run(_run_api_flow())
    store.close()


# ----------------------------------------------------------------------
# Test 7: Mid-recompute crash -> maintenance 503 guard -> resume publish AND rollback recovery
# ----------------------------------------------------------------------

def test_phase_c_mid_recompute_failure_maintenance_pause_resume_and_rollback(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]
    rel_r1 = compile_m2_release(
        {
            "releaseId": "rel_crash_r1",
            "lexiconDir": str(lex_dir),
            "equivalenceTablePath": str(lex_dir / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "approvedRules": [],
            "declaredGroups": [],
        },
        profile=compiled,
    )
    items = [
        _make_item_entry(
            compiled=compiled,
            m2_release=rel_r1,
            record_id=f"rec_c_{i:02d}",
            category="箱包",
            attributes={"brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"}},
            field_texts={"title": f"星辉 星篮子 #{i}", "brand_name": "星辉"},
        )
        for i in range(40)
    ]
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=items, m2_release=rel_r1, seed_declared_groups=True)

    rel_r2_doc = {
        "releaseId": "rel_crash_r2",
        "parentReleaseId": "rel_crash_r1",
        "lexiconDir": str(lex_dir),
        "equivalenceTablePath": str(lex_dir / "equivalence.json"),
        "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
        "approvedRules": [
            {
                "ruleId": "r_crash_star",
                "attrCode": "series",
                "surface": "星篮子",
                "brandScope": "brand_alpha",
                "targetConceptId": "series_alpha_star",
                "ruleKind": "nickname",
            }
        ],
        "declaredGroups": [],
    }

    # Inject crash on chunk_idx == 1 (AFTER chunk 0 of 32 items ALREADY committed!)
    def _fail_second_chunk(chunk_idx: int, _conn: sqlite3.Connection) -> None:
        if chunk_idx == 1:
            raise RuntimeError("simulated disk full on chunk 1")

    with pytest.raises(RuntimeError, match="simulated disk full on chunk 1"):
        publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=rel_r2_doc),
            release_snapshot=rel_r2_doc,
            operator="op_crash",
            reason="测试中途失败",
            max_chunk_size=32,
            inject_chunk_error_hook=_fail_second_chunk,
        )

    # Profile MUST remain on rel_crash_r1 with maintenance_job_id SET!
    mstate = store.get_profile_maintenance_state(pid)
    assert mstate["activeReleaseId"] == "rel_crash_r1"
    assert mstate["maintenanceJobId"] is not None
    assert mstate["maintenanceJob"]["status"] == "failed"

    # Normal reads (FastAPI GET /groups) and normal writes MUST be paused (HTTP 503 / ProfileMaintenanceError)!
    app = _make_test_app(store)

    async def _check_503() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            client.headers["X-Product-Hub-CSRF"] = (await client.get("/desktop/product-intel/csrf-token")).json()["csrfToken"]
            r_g = await client.get(f"/desktop/product-intel/groups?profileId={pid}")
            assert r_g.status_code == 503
            assert r_g.json()["detail"]["code"] == "profile_maintenance"
            r_c = await client.post(
                "/desktop/product-intel/groups",
                json={"profileId": pid, "attrCode": "color", "canonicalName": "维护期禁写"},
            )
            assert r_c.status_code == 503

    asyncio.run(_check_503())
    with pytest.raises(ProfileMaintenanceError):
        commit_v4_chunk(store, profile_id=pid, profile_version=1, items=[items[0]], m2_release=rel_r1)

    # Recovery Path A: Resume / retry publish -> completes cleanly, clears maintenance, matches full rebuild!
    res_resume = publish_review_release(
        store,
        profile_id=pid,
        **_preview_args(store, pid, release_snapshot=rel_r2_doc),
        release_snapshot=rel_r2_doc,
        operator="op_crash",
        reason="续算恢复R2",
        max_chunk_size=32,
    )
    assert res_resume["resumedFromJobId"] == mstate["maintenanceJobId"]
    assert res_resume["toReleaseId"] == "rel_crash_r2"
    assert store.get_profile_maintenance_state(pid)["maintenanceJobId"] is None
    assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == "rel_crash_r2"

    rel_r2_compiled = load_m2_release(store.get_v4_release("rel_crash_r2")["snapshot"], profile=compiled)
    eq_a = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r2_compiled)
    assert eq_a["equivalent"] is True, eq_a["diffs"]
    assert eq_a["a10Incremental"]["drift_groups"] == 0

    # Recovery Path B: Crash mid-way on R3, then choose ROLLBACK to R2 instead of retrying R3!
    rel_r3_doc = {
        **rel_r2_doc,
        "releaseId": "rel_crash_r3",
        "parentReleaseId": "rel_crash_r2",
        "approvedRules": [
            {
                "ruleId": "r_crash_orbit",
                "attrCode": "series",
                "surface": "星篮子",
                "brandScope": "brand_alpha",
                "targetConceptId": "series_alpha_orbit",
                "ruleKind": "nickname",
            }
        ],
    }
    with pytest.raises(RuntimeError, match="simulated disk full on chunk 1"):
        publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=rel_r3_doc),
            release_snapshot=rel_r3_doc,
            operator="op_crash",
            reason="测试R3中途失败后回滚",
            max_chunk_size=32,
            inject_chunk_error_hook=_fail_second_chunk,
        )
    assert store.get_profile_maintenance_state(pid)["maintenanceJobId"] is not None

    rb_after_crash = rollback_review_release(
        store,
        profile_id=pid,
        **_preview_args(store, pid, target_release_id="rel_crash_r2"),
        target_release_id="rel_crash_r2",
        operator="op_crash",
        reason="中止R3并回滚R2",
        max_chunk_size=32,
    )
    assert rb_after_crash["toReleaseId"] == "rel_crash_r2"
    assert store.get_profile_maintenance_state(pid)["maintenanceJobId"] is None
    eq_b = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r2_compiled)
    assert eq_b["equivalent"] is True, eq_b["diffs"]
    assert eq_b["a10Incremental"]["drift_groups"] == 0
    store.close()


# ----------------------------------------------------------------------
# Test 8 & 9: Brand-only nicknames + official global retention + dual-slot (style + series)
# ----------------------------------------------------------------------

def test_phase_c_brand_only_nicknames_and_dual_slot_style_plus_series(tmp_path: Path) -> None:
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]

    # Create synthetic nickname_surfaces_reviewed.json matching exact 3.0.8 schema
    nick_doc = {
        "version": "3.0.8-synth",
        "entries": [
            {
                "concept_id": "series_alpha_star",
                "canonical_name": "星耀",
                "surface": "星云包",
                "normalized_key": "星云包",
                "is_canonical": False,
                "export_global_key": True,
                "kind": "nickname",
                "brand_scope": ["brand_alpha"],
                "brand_only": True,
            },
            {
                "concept_id": "series_alpha_star",
                "canonical_name": "星耀",
                "surface": "星耀正式款",
                "normalized_key": "星耀正式款",
                "is_canonical": False,
                "export_global_key": True,
                "kind": "official",
                "brand_scope": ["brand_alpha"],
                "brand_only": False,
            },
        ],
        "cross_attr_non_series_collisions": [
            {
                "concept_id": "bag_style_handbag",
                "applicable_attrs": ["bag_style"],
                "canonical_name": "手提包",
                "surface": "星云包",
                "export_global_key": True,
                "brand_scope": None,
            },
            {
                "concept_id": "bag_style_handbag",
                "applicable_attrs": ["bag_style"],
                "canonical_name": "手提包",
                "surface": "星篮子",
                "export_global_key": True,
                "brand_scope": None,
            },
        ],
    }
    nick_path = tmp_path / "nick_reviewed.json"
    nick_path.write_text(json.dumps(nick_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Approved main-chat decisions: "星篮子" maps to series_alpha_star under brand_alpha AND series_beta_tide under brand_beta!
    approved_decisions = [
        {
            "attrCode": "series",
            "surface": "星篮子",
            "brandScope": "brand_alpha",
            "targetConceptId": "series_alpha_star",
            "ruleKind": "nickname",
        },
        {
            "attrCode": "series",
            "surface": "星篮子",
            "brandScope": "brand_beta",
            "targetConceptId": "series_beta_tide",
            "ruleKind": "nickname",
        },
    ]

    rel_out = tmp_path / "frozen_cand_release.json"
    frozen_doc, rel = build_m2_candidate_release(
        release_id="rel_synth_308_cand",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        allowed_equivalence_exceptions=[("shape_rect_a", "shape_rect_b")],
        nickname_surfaces_path=nick_path,
        approved_decisions=approved_decisions,
        out_path=rel_out,
        profile=compiled,
    )
    assert frozen_doc["buildSummary"]["brandOnlySurfaceCount"] == 1
    assert frozen_doc["buildSummary"]["nicknameRulesGenerated"] == 1
    assert frozen_doc["buildSummary"]["decisionRulesAdded"] == 2
    assert frozen_doc["buildSummary"]["crossAttrCollisionCount"] == 2
    assert rel_out.is_file()

    # Reload frozen release independently and verify digest matches
    rel_reloaded = load_m2_release(rel_out, profile=compiled)
    assert rel_reloaded.release_digest == rel.release_digest

    # --- Part A: brand_only=true enforcement ("星云包") vs official global ("星耀正式款") ---
    # 1. No brand + "星云包" (even if M1 mistakenly matched series_alpha_star globally!) -> series MUST be MISSING, bag_style = 手提包!
    e_no_brand = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_bo_nobrand",
        category="箱包",
        attributes={
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星云包", "conceptId": "bag_style_handbag"},
            "series": {"code": "series", "status": "ok", "value": "星耀", "rawValue": "星云包", "span": "星云包", "conceptId": "series_alpha_star"},
        },
        field_texts={"title": "黑色 星云包 手提包"},
    )
    p_nb = result_to_prediction_record(e_no_brand["result"])
    assert p_nb["attributes"]["bag_style"] == "手提包" and p_nb["groups"]["bag_style"] is not None
    assert p_nb["attributes"]["series"] == "MISSING" and p_nb["groups"]["series"] is None

    # 2. Wrong brand (brand_gamma) + "星云包" -> series MUST be MISSING, bag_style = 手提包!
    e_wrong_brand = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_bo_wrongbrand",
        category="箱包",
        attributes={
            "brand": {"code": "brand", "status": "ok", "value": "晨雾", "rawValue": "晨雾", "conceptId": "brand_gamma"},
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星云包", "conceptId": "bag_style_handbag"},
            "series": {"code": "series", "status": "ok", "value": "星耀", "rawValue": "星云包", "span": "星云包", "conceptId": "series_alpha_star"},
        },
        field_texts={"title": "晨雾 星云包 手提包", "brand_name": "晨雾"},
    )
    p_wb = result_to_prediction_record(e_wrong_brand["result"])
    assert p_wb["attributes"]["bag_style"] == "手提包" and p_wb["groups"]["bag_style"] is not None
    assert p_wb["attributes"]["series"] == "MISSING" and p_wb["groups"]["series"] is None

    # 3. Matching brand (brand_alpha) + "星云包" (even if M1 missed series because bag_style took it!) -> BOTH bag_style AND series emit!
    e_match_brand = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_bo_match",
        category="箱包",
        attributes={
            "brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"},
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星云包", "conceptId": "bag_style_handbag"},
        },
        field_texts={"title": "星辉 星云包 黑色", "brand_name": "星辉"},
    )
    p_mb = result_to_prediction_record(e_match_brand["result"])
    assert p_mb["attributes"]["bag_style"] == "手提包" and p_mb["groups"]["bag_style"] is not None
    assert p_mb["attributes"]["series"] == "星耀" and p_mb["groups"]["series"] is not None
    assert e_match_brand["result"]["groups"]["series"]["scopeKey"] == "brand:brand_alpha"
    assert e_match_brand["result"]["groups"]["bag_style"]["scopeKey"] == ""

    # 4. Official name ("星耀正式款", brand_only=false) with NO brand -> retains global lookup!
    e_official_global = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_official_global",
        category="箱包",
        attributes={
            "series": {"code": "series", "status": "ok", "value": "星耀", "rawValue": "星耀正式款", "span": "星耀正式款", "conceptId": "series_alpha_star"},
        },
        field_texts={"title": "星耀正式款 手提包"},
    )
    p_og = result_to_prediction_record(e_official_global["result"])
    assert p_og["attributes"]["series"] == "星耀" and p_og["groups"]["series"] is not None

    # --- Part B: Same surface ("星篮子") simultaneously emits BOTH bag_style AND brand-scoped series ---
    e_dual_alpha = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_dual_alpha",
        category="箱包",
        attributes={
            "brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"},
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星篮子", "conceptId": "bag_style_handbag"},
        },
        field_texts={"title": "星辉 星篮子 黑色", "brand_name": "星辉"},
    )
    e_dual_beta = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_dual_beta",
        category="箱包",
        attributes={
            "brand": {"code": "brand", "status": "ok", "value": "月澜", "rawValue": "月澜", "conceptId": "brand_beta"},
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星篮子", "conceptId": "bag_style_handbag"},
        },
        field_texts={"title": "月澜 星篮子 黑色", "brand_name": "月澜"},
    )
    e_dual_gamma = _make_item_entry(
        compiled=compiled,
        m2_release=rel_reloaded,
        record_id="rec_dual_gamma",
        category="箱包",
        attributes={
            "brand": {"code": "brand", "status": "ok", "value": "晨雾", "rawValue": "晨雾", "conceptId": "brand_gamma"},
            "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星篮子", "conceptId": "bag_style_handbag"},
        },
        field_texts={"title": "晨雾 星篮子 黑色", "brand_name": "晨雾"},
    )

    p_da = result_to_prediction_record(e_dual_alpha["result"])
    p_db = result_to_prediction_record(e_dual_beta["result"])
    p_dg = result_to_prediction_record(e_dual_gamma["result"])

    # All 3 share the EXACT same unscoped bag_style group!
    assert p_da["attributes"]["bag_style"] == "手提包"
    assert p_db["attributes"]["bag_style"] == "手提包"
    assert p_dg["attributes"]["bag_style"] == "手提包"
    assert p_da["groups"]["bag_style"] == p_db["groups"]["bag_style"] == p_dg["groups"]["bag_style"]

    # Series slot emits brand-specific groups for Alpha & Beta (DISTINCT group codes!), and MISSING for Gamma!
    assert p_da["attributes"]["series"] == "星耀"
    assert p_db["attributes"]["series"] == "潮汐"
    assert p_dg["attributes"].get("series", "MISSING") == "MISSING" and p_dg["groups"].get("series") is None
    assert p_da["groups"]["series"] != p_db["groups"]["series"]

    # Commit all items to SQLite and verify A10 = 0 drift, 0 cross-domain conflicts!
    commit_v4_chunk(
        store,
        profile_id=pid,
        profile_version=1,
        items=[e_no_brand, e_wrong_brand, e_match_brand, e_official_global, e_dual_alpha, e_dual_beta, e_dual_gamma],
        m2_release=rel_reloaded,
        seed_declared_groups=True,
    )
    a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=pid))
    assert a10["status"] == "pass"
    assert a10["drift_groups"] == 0
    assert a10["material_conflict_groups"] == 0
    assert a10["missing_groups"] == 0
    store.close()


def test_phase_c_rollback_restores_brand_only_invalidated_m1_slot_losslessly(tmp_path: Path) -> None:
    """Verify R1 (unrestricted) -> R2 (brand_only blocks brandless nickname) -> rollback R1 equals full R1 rebuild."""
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]

    rel_r1 = compile_m2_release(
        {
            "releaseId": "rel_bo_rb_r1",
            "lexiconDir": str(lex_dir),
            "equivalenceTablePath": str(lex_dir / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "approvedRules": [],
            "declaredGroups": [],
        },
        profile=compiled,
    )
    rel_r2_doc = {
        "releaseId": "rel_bo_rb_r2",
        "parentReleaseId": "rel_bo_rb_r1",
        "lexiconDir": str(lex_dir),
        "equivalenceTablePath": str(lex_dir / "equivalence.json"),
        "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
        "brandOnlySurfaces": [
            {"attrCode": "series", "surface": "星云包", "brandScope": "brand_alpha", "targetConceptId": "series_alpha_star"}
        ],
        "approvedRules": [
            {
                "ruleId": "r_bo_cloud",
                "attrCode": "series",
                "surface": "星云包",
                "brandScope": "brand_alpha",
                "targetConceptId": "series_alpha_star",
                "ruleKind": "nickname",
            }
        ],
        "declaredGroups": [],
    }

    # Item 1 has NO brand and M1 globally matched "星云包" -> series_alpha_star under R1
    # Item 2 has brand_alpha and "星云包"
    entries = [
        _make_item_entry(
            compiled=compiled,
            m2_release=rel_r1,
            record_id="rec_rb_nobrand",
            category="箱包",
            attributes={
                "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星云包", "conceptId": "bag_style_handbag"},
                "series": {"code": "series", "status": "ok", "value": "星耀", "rawValue": "星云包", "span": "星云包", "conceptId": "series_alpha_star"},
            },
            field_texts={"title": "黑色 星云包 手提包"},
        ),
        _make_item_entry(
            compiled=compiled,
            m2_release=rel_r1,
            record_id="rec_rb_alpha",
            category="箱包",
            attributes={
                "brand": {"code": "brand", "status": "ok", "value": "星辉", "rawValue": "星辉", "conceptId": "brand_alpha"},
                "bag_style": {"code": "bag_style", "status": "ok", "value": "手提包", "rawValue": "星云包", "conceptId": "bag_style_handbag"},
                "series": {"code": "series", "status": "ok", "value": "星耀", "rawValue": "星云包", "span": "星云包", "conceptId": "series_alpha_star"},
            },
            field_texts={"title": "星辉 星云包 手提包", "brand_name": "星辉"},
        ),
    ]
    commit_v4_chunk(store, profile_id=pid, profile_version=1, items=entries, m2_release=rel_r1, seed_declared_groups=True)
    assert store.list_groups(profile_id=pid, attr_code="series")[0]["hitCount"] == 2

    # Publish R2: rec_rb_nobrand loses series group (hit_count drops 2 -> 1)!
    publish_review_release(
        store,
        profile_id=pid,
        **_preview_args(store, pid, release_snapshot=rel_r2_doc),
        release_snapshot=rel_r2_doc,
        operator="op_bo",
        reason="启用俗称限品牌",
    )
    assert store.list_groups(profile_id=pid, attr_code="series")[0]["hitCount"] == 1
    rel_r2_c = load_m2_release(store.get_v4_release("rel_bo_rb_r2")["snapshot"], profile=compiled)
    eq2 = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r2_c)
    assert eq2["equivalent"] is True, eq2["diffs"]

    # Rollback to R1: rec_rb_nobrand losslessly restores its original M1 series slot (hit_count returns 1 -> 2)!
    rollback_review_release(
        store,
        profile_id=pid,
        **_preview_args(store, pid, target_release_id="rel_bo_rb_r1"),
        target_release_id="rel_bo_rb_r1",
        operator="op_bo",
        reason="回滚验证无损还原",
    )
    assert store.list_groups(profile_id=pid, attr_code="series")[0]["hitCount"] == 2
    eq1 = verify_release_equivalence_against_full_rebuild(store, compiled=compiled, target_release=rel_r1)
    assert eq1["equivalent"] is True, eq1["diffs"]
    store.close()


def test_phase_c_cli_scripts_end_to_end_synthetic(tmp_path: Path) -> None:
    """Smoke-test `scripts/v4_review_cli.py` and `scripts/build_m2_release.py` end-to-end on synthetic data."""
    import scripts.build_m2_release as build_cli
    import scripts.v4_review_cli as review_cli

    store_dir = tmp_path / "cli_store"
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    store.close()
    # Reuse store's data dir
    store_dir = store.data_dir
    pid = profile["id"]

    # Build base frozen release via scripts/build_m2_release.py (declare dual-slot collision "星篮子")
    nick_path = tmp_path / "cli_nicknames.json"
    nick_path.write_text(
        json.dumps(
            {
                "version": "synth",
                "entries": [],
                "cross_attr_non_series_collisions": [
                    {
                        "surface": "星篮子",
                        "applicable_attrs": ["bag_style"],
                        "non_series_concept_ids": ["bag_style_handbag"],
                        "note": "synthetic dual-slot nickname collision",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    base_rel_path = tmp_path / "rel_cli_v1.json"
    rc = build_cli.main(
        [
            "--release-id",
            "rel_cli_v1",
            "--lexicon-dir",
            str(lex_dir),
            "--equivalence",
            str(lex_dir / "equivalence.json"),
            "--nickname-surfaces",
            str(nick_path),
            "--no-default-equivalence-exception",
            "--allowed-equivalence-exception",
            "shape_rect_a:shape_rect_b",
            "--out",
            str(base_rel_path),
        ]
    )
    assert rc == 0 and base_rel_path.is_file()

    # Seed allowlist + synthetic records JSONL
    allow_ids = ["cli_rec_1", "cli_rec_2", "cli_rec_3"]
    allow_path = tmp_path / "cli_allow.json"
    allow_path.write_text(
        json.dumps(
            {
                "schema_version": "allowed-ids-v1",
                "allowed_count": 3,
                "sha256": compute_record_ids_sha256(allow_ids),
                "record_ids": allow_ids,
            }
        ),
        encoding="utf-8",
    )
    recs_path = tmp_path / "cli_recs.jsonl"
    recs = [
        {
            "id": f"cli_rec_{i}",
            "datasetName": "ds_synth_a",
            "payload": {
                "title": f"星辉 星篮子 手提包 #{i}",
                "category_name": "箱包",
                "brand_name": "星辉",
                "series_name": "星篮子",
            },
        }
        for i in (1, 2, 3)
    ]
    recs_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")

    # 1. mine
    mine_rep = tmp_path / "mine_rep.json"
    assert (
        review_cli.main(
            [
                "mine",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--m2-release",
                str(base_rel_path),
                "--allowlist",
                str(allow_path),
                "--records-jsonl",
                str(recs_path),
                "--batch-id",
                "cli_b1",
                "--out-report",
                str(mine_rep),
            ]
        )
        == 0
    )

    # 2. gen-votes
    req_9b = tmp_path / "cli_req_9b.jsonl"
    req_4b = tmp_path / "cli_req_4b.jsonl"
    assert (
        review_cli.main(
            [
                "gen-votes",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--batch-id",
                "cli_b1",
                "--m2-release",
                str(base_rel_path),
                "--out-9b",
                str(req_9b),
                "--out-4b",
                str(req_4b),
            ]
        )
        == 0
    )
    req_lines = [json.loads(ln) for ln in req_9b.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(req_lines) >= 1
    target_cand = next(r for r in req_lines if r["attrCode"] == "series" and r["normalizedSurface"] == "星篮子")

    # 3. import-votes (mock recorded votes)
    v9_p = tmp_path / "cli_v9.jsonl"
    v4_p = tmp_path / "cli_v4.jsonl"
    vote_body = {
        "candidateId": target_cand["candidateId"],
        "status": "ok",
        "hasImage": False,
        "vote": {
            "action": "approve_alias",
            "attr_code": "series",
            "brand_scope": "brand_alpha",
            "target_concept_id": "series_alpha_star",
            "rule_kind": "nickname",
            "applicable_categories": [],
            "allowed_fields": [],
            "brand_only": True,
            "evidence_quotes": ["星篮子"],
            "reason": "一致同意",
        },
    }
    v9_p.write_text(json.dumps(vote_body, ensure_ascii=False) + "\n", encoding="utf-8")
    v4_p.write_text(json.dumps(vote_body, ensure_ascii=False) + "\n", encoding="utf-8")
    assert (
        review_cli.main(
            [
                "import-votes",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--batch-id",
                "cli_b1",
                "--m2-release",
                str(base_rel_path),
                "--votes-9b",
                str(v9_p),
                "--votes-4b",
                str(v4_p),
            ]
        )
        == 0
    )

    # 4. export-review
    rev_j = tmp_path / "cli_review.json"
    rev_m = tmp_path / "cli_review.md"
    assert (
        review_cli.main(
            [
                "export-review",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--batch-id",
                "cli_b1",
                "--out-json",
                str(rev_j),
                "--out-md",
                str(rev_m),
            ]
        )
        == 0
    )
    assert json.loads(rev_j.read_text(encoding="utf-8"))["agreeCount"] == 1
    rev_dec = tmp_path / "cli_review_decisions.json"
    assert rev_dec.is_file()
    dec_batches = json.loads(rev_dec.read_text(encoding="utf-8"))
    assert len(dec_batches) == 1 and dec_batches[0]["action"] == "approve"

    # 5. decide
    assert (
        review_cli.main(
            [
                "decide",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--m2-release",
                str(base_rel_path),
                "--candidate-ids",
                target_cand["candidateId"],
                "--action",
                "approve",
                "--operator",
                "cli_op",
                "--reason",
                "CLI批准测试",
                "--idempotency-key",
                "cli_idem_1",
            ]
        )
        == 0
    )

    # 6. Build candidate release reading approved decisions directly from store!
    cand_rel_path = tmp_path / "rel_cli_v2.json"
    assert (
        build_cli.main(
            [
                "--release-id",
                "rel_cli_v2",
                "--parent-release-id",
                "rel_cli_v1",
                "--lexicon-dir",
                str(lex_dir),
                "--equivalence",
                str(lex_dir / "equivalence.json"),
                "--no-default-equivalence-exception",
                "--allowed-equivalence-exception",
                "shape_rect_a:shape_rect_b",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--out",
                str(cand_rel_path),
            ]
        )
        == 0
    )
    cand_doc = json.loads(cand_rel_path.read_text(encoding="utf-8"))
    assert cand_doc["buildSummary"]["decisionRulesAdded"] == 1

    # Seed the 3 synthetic items into pi_items under rel_cli_v1 so publish/rollback recomputes real items
    base_rel_obj = load_m2_release(base_rel_path, profile=compiled)
    seed_store = ProductIntelStore(store_dir)
    seed_entries = [
        _make_item_entry(
            compiled=compiled,
            m2_release=base_rel_obj,
            record_id=f"cli_rec_{i}",
            category="箱包",
            attributes={
                "brand": {
                    "code": "brand",
                    "status": "ok",
                    "value": "星辉",
                    "rawValue": "星辉",
                    "sourceField": "brand_name",
                    "span": "星辉",
                    "conceptId": "brand_alpha",
                },
                "series": {"code": "series", "status": "missing", "value": None},
            },
            field_texts={
                "title": f"星辉 星篮子 手提包 #{i}",
                "category_name": "箱包",
                "brand_name": "星辉",
                "series_name": "星篮子",
            },
        )
        for i in (1, 2, 3)
    ]
    commit_v4_chunk(
        seed_store,
        profile_id=pid,
        profile_version=compiled.profile_version,
        items=seed_entries,
        m2_release=base_rel_obj,
        seed_declared_groups=True,
    )
    seed_store.close_v4_writer(checkpoint_truncate=True)
    seed_store.close()

    # 7. Publish & rollback with --verify-equivalence
    pub2 = tmp_path / "pub2.json"
    rb1 = tmp_path / "rb1.json"
    assert (
        review_cli.main(
            [
                "publish",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--release-json",
                str(cand_rel_path),
                "--operator",
                "cli_op",
                "--reason",
                "发布v2",
                "--out-report",
                str(pub2),
            ]
        )
        == 0
    )
    pub2_doc = json.loads(pub2.read_text(encoding="utf-8"))
    assert pub2_doc["actuallyChangedItems"] == 3
    assert pub2_doc["equivalenceCheck"]["equivalent"] is True
    assert (
        review_cli.main(
            [
                "rollback",
                "--store-dir",
                str(store_dir),
                "--profile-id",
                pid,
                "--release-id",
                "rel_cli_v1",
                "--operator",
                "cli_op",
                "--reason",
                "回滚到v1",
                "--out-report",
                str(rb1),
            ]
        )
        == 0
    )
    assert json.loads(rb1.read_text(encoding="utf-8"))["equivalenceCheck"]["equivalent"] is True



# ----------------------------------------------------------------------
# Reworked Voting Pipeline Tests (Prescreen, <=8 Options, Compact Prompt,
# Retry/Fence Parsing, Core-Field Adjudication, Sectioned Review Tables)
# ----------------------------------------------------------------------

def _write_prescreen_lexicon(lex_dir: Path, *, include_r65: bool) -> Path:
    """Create a fictional lexicon with R6.1, R6.4, optional R6.5, and A4 size regex."""
    _write_synthetic_lexicon(lex_dir, version="3.0.9-synth" if include_r65 else "3.0.8-synth")

    # Add 4 fictional brands sharing a requires_brand_scope generic series for R6.4 multi-brand testing
    concepts_doc = json.loads((lex_dir / "concepts.json").read_text(encoding="utf-8"))
    for b_idx, (bid, bname) in enumerate(
        [
            ("brand_delta", "云岚"),
            ("brand_epsilon", "霜辰"),
        ],
        start=1,
    ):
        concepts_doc["concepts"].append(
            {
                "concept_id": bid,
                "canonical_name": bname,
                "applicable_attrs": ["brand"],
                "applicable_categories": ["*"],
                "synonym_entries": [{"surface": bname, "normalized_key": bname}],
            }
        )
    for bid in ("brand_beta", "brand_gamma", "brand_delta", "brand_epsilon"):
        concepts_doc["concepts"].append(
            {
                "concept_id": f"series_{bid}_classic_generic",
                "canonical_name": "经典系列",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": [bid],
                "requires_brand_scope": True,
                "export_global_key": False,
                "synonym_entries": [{"surface": "经典系列", "normalized_key": "经典系列"}],
            }
        )
    (lex_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Add A4 case_diameter_mm regex to open_value_rules.json
    open_doc = json.loads((lex_dir / "open_value_rules.json").read_text(encoding="utf-8"))
    open_doc["open_attributes"]["case_diameter_mm"] = {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "validation_regex": r"^\d+(?:\.\d+)?mm$",
        "required_units": ["mm"],
    }
    (lex_dir / "open_value_rules.json").write_text(json.dumps(open_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Add R6.1, R6.4, and optionally R6.5 to normalization_and_rules.json
    norm_doc = json.loads((lex_dir / "normalization_and_rules.json").read_text(encoding="utf-8"))
    norm_doc["rules"].append(
        {
            "rule_id": "R6.1",
            "params": {
                "category_words": ["男士腕表", "手表"],
                "generic_words": ["精选款", "watches", "men"],
            },
        }
    )
    norm_doc["rules"].append(
        {
            "rule_id": "R6.4",
            "params": {
                "restricted_words": ["热销款", "通用款"],
            },
        }
    )
    if include_r65:
        norm_doc["rules"].append(
            {
                "rule_id": "R6.5",
                "params": {
                    "logo_marks": ["双星标", "星徽章"],
                    "pattern_words": ["星格纹", "云朵印花"],
                    "descriptor_words": ["摩登风", "复古气质"],
                },
            }
        )
    (lex_dir / "normalization_and_rules.json").write_text(json.dumps(norm_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # Recompute manifest sha256
    files_meta = {}
    for fn in ("concepts.json", "open_value_rules.json", "normalization_and_rules.json", "equivalence.json"):
        files_meta[fn] = {"sha256": hashlib.sha256((lex_dir / fn).read_bytes()).hexdigest()}
    (lex_dir / "manifest.json").write_text(
        json.dumps({"version": concepts_doc["version"], "files": files_meta}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return lex_dir


def test_phase_c_prescreening_rules_and_r65_toggle(tmp_path: Path) -> None:
    """Prescreening excludes color/category/generic/R6.4/R6.5/numeric shapes and skips R6.5 cleanly when absent."""
    # --- A. With R6.5 present ---
    lex_with_r65 = _write_prescreen_lexicon(tmp_path / "lex_r65", include_r65=True)
    store = ProductIntelStore(tmp_path / "store_r65")
    bundle = _build_synthetic_bundle(lex_with_r65)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    pid = profile["id"]
    rel_r65 = compile_m2_release(
        {
            "releaseId": "rel_ps_r65",
            "lexiconDir": str(lex_with_r65),
            "equivalenceTablePath": str(lex_with_r65 / "equivalence.json"),
            "allowedEquivalenceExceptions": [["shape_rect_a", "shape_rect_b"]],
            "crossAttrCollisions": [
                {
                    "surface": "星篮子",
                    "applicable_attrs": ["bag_style"],
                    "non_series_concept_ids": ["bag_style_handbag"],
                }
            ],
            "approvedRules": [],
            "declaredGroups": [],
        },
        profile=compiled,
    )
    ctx_r65 = build_prescreen_context(rel_r65, compiled=compiled)
    assert ctx_r65.r65_available is True

    # Other attribute concepts (color, bag_style, material, category)
    for surf, expected_attr in [
        ("黑色", "color"),
        ("手提包", "bag_style"),
        ("精钢", "case_material"),
        ("箱包", "category"),
        ("星辉 手提包", "bag_style"),
    ]:
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is True, (surf, reasons)
        assert primary == "other_attr_concept"
        assert any(f"other_attr_concept:{expected_attr}" in r for r in reasons), reasons

    # R6.1 category / generic / placeholder / English generic phrase / slash composite
    for surf, expected_cat in [
        ("未知", "r6_1_placeholder"),
        ("背包", "r6_1_category_or_generic"),
        ("精选款", "r6_1_category_or_generic"),
        ("MEN'S WATCHES", "r6_1_category_or_generic"),
        ("黑色/手提包", "r6_1_category_or_generic"),
    ]:
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is True, (surf, reasons)
        assert primary == expected_cat, (surf, primary, reasons)

    # R6.4 generic restricted (from R6.4 params and >=4-brand colliding generic)
    for surf in ("热销款", "经典系列"):
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is True, (surf, reasons)
        assert primary == "r6_4_generic_restricted", (surf, primary, reasons)

    # R6.5 logo_marks / pattern_words / descriptor_words
    for surf, sub_key in [
        ("双星标", "logo_marks"),
        ("星格纹", "pattern_words"),
        ("摩登风", "descriptor_words"),
    ]:
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is True, (surf, reasons)
        assert primary == "r6_5_logo_or_pattern"
        assert any(sub_key in r for r in reasons), reasons

    # Pure numeric, pure size/season, pure model-code shape
    for surf in ("12345", "40mm", "2025年", "AB-12345"):
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is True, (surf, reasons)
        assert primary == "numeric_size_or_model_shape", (surf, primary, reasons)

    # Dual-slot collision ("星篮子") and valid fictional nickname ("兴耀") MUST NOT be screened out
    for surf in ("星篮子", "兴耀"):
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_r65,
        )
        assert ok is False, (surf, reasons, primary)

    # End-to-end mining with prescreening: screened candidates persisted with vote_status='screened_out',
    # excluded from gen-votes, reported in mine_report["prescreen"], and exported to review table section 5.
    recs = [
        # Screened out: color in series_other_name ("黑色")
        {"id": "ps_1", "datasetName": "ds_synth_b", "payload": {"title": "星辉 黑色 手提包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "黑色"}},
        {"id": "ps_2", "datasetName": "ds_synth_b", "payload": {"title": "星辉 黑色 托特包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "黑色"}},
        # Screened out: R6.5 descriptor ("摩登风")
        {"id": "ps_3", "datasetName": "ds_synth_b", "payload": {"title": "星辉 摩登风 手提包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "摩登风"}},
        {"id": "ps_4", "datasetName": "ds_synth_b", "payload": {"title": "星辉 摩登风 托特包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "摩登风"}},
        # Screened out: pure model code shape ("AB-12345")
        {"id": "ps_5", "datasetName": "ds_synth_b", "payload": {"title": "星辉 AB-12345 手提包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "AB-12345"}},
        {"id": "ps_6", "datasetName": "ds_synth_b", "payload": {"title": "星辉 AB-12345 托特包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "AB-12345"}},
        # Kept for voting: real fictional nickname ("兴耀", homophone of "星耀", not already matched by CPU)
        {"id": "ps_7", "datasetName": "ds_synth_b", "payload": {"title": "星辉 兴耀 手提包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "兴耀"}},
        {"id": "ps_8", "datasetName": "ds_synth_b", "payload": {"title": "星辉 兴耀 托特包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "兴耀"}},
    ]
    allow_ids = [r["id"] for r in recs]
    allow_path = tmp_path / "ps_allow.json"
    allow_path.write_text(
        json.dumps(
            {
                "schema_version": "allowed-ids-v1",
                "allowed_count": len(allow_ids),
                "sha256": compute_record_ids_sha256(allow_ids),
                "record_ids": allow_ids,
            }
        ),
        encoding="utf-8",
    )
    allow = load_and_verify_allowlist(allow_path)
    mine_rep = mine_candidates_from_records(
        store,
        compiled=compiled,
        allowlist=allow,
        records=recs,
        batch_id="batch_ps_r65",
        m2_release=rel_r65,
        min_distinct_items=2,
        workers=1,
    )
    ps_stats = mine_rep["prescreen"]
    assert ps_stats["r65RulePresent"] is True
    assert ps_stats["beforePrescreen"] == 4
    assert ps_stats["screenedOutCount"] == 3
    assert ps_stats["remainingForVoteCount"] == 1
    assert ps_stats["byReason"]["other_attr_concept"] == 1
    assert ps_stats["byReason"]["r6_5_logo_or_pattern"] == 1
    assert ps_stats["byReason"]["numeric_size_or_model_shape"] == 1

    # generate_vote_requests MUST skip screened_out candidates
    gen_rep = generate_vote_requests(
        store,
        profile_id=pid,
        m2_release=rel_r65,
        compiled=compiled,
        batch_id="batch_ps_r65",
        out_9b_path=tmp_path / "ps_req_9b.jsonl",
        out_4b_path=tmp_path / "ps_req_4b.jsonl",
    )
    assert gen_rep["candidateCount"] == 1
    ps_reqs_9b = [json.loads(ln) for ln in (tmp_path / "ps_req_9b.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(ps_reqs_9b) == 1 and ps_reqs_9b[0]["normalizedSurface"] == "兴耀"

    # export_review_tables includes all 3 screened_out candidates in section 5
    exp_rep = export_review_tables(
        store,
        profile_id=pid,
        batch_id="batch_ps_r65",
        out_json_path=tmp_path / "ps_review.json",
        out_md_path=tmp_path / "ps_review.md",
        out_decisions_json_path=tmp_path / "ps_decisions.json",
    )
    assert exp_rep["screenedOutCount"] == 3
    assert {c["normalizedSurface"] for c in exp_rep["screenedOut"]} == {"黑色", "摩登风", "ab-12345"}
    md_text = (tmp_path / "ps_review.md").read_text(encoding="utf-8")
    assert "5. 预筛排除" in md_text
    assert "r6_5_logo_or_pattern" in md_text
    store.close()

    # --- B. With R6.5 ABSENT: R6.5 terms are skipped cleanly ---
    lex_no_r65 = _write_prescreen_lexicon(tmp_path / "lex_no_r65", include_r65=False)
    _snap_no_r65, rel_no_r65 = build_m2_candidate_release(
        release_id="rel_ps_no_r65",
        lexicon_dir=lex_no_r65,
        equivalence_path=lex_no_r65 / "equivalence.json",
        allowed_equivalence_exceptions=frozenset({("shape_rect_a", "shape_rect_b")}),
        profile=None,
    )
    ctx_no_r65 = build_prescreen_context(rel_no_r65, compiled=None)
    assert ctx_no_r65.r65_available is False
    for surf in ("双星标", "星格纹", "摩登风"):
        ok, reasons, primary = prescreen_review_candidate(
            attr_code="series",
            brand_scope="brand_alpha",
            normalized_surface=surf,
            raw_surface=surf,
            ctx=ctx_no_r65,
        )
        assert ok is False, (surf, reasons, primary)
    # Non-R6.5 checks (e.g. color) still work when R6.5 is absent
    ok_c, _, primary_c = prescreen_review_candidate(
        attr_code="series",
        brand_scope="brand_alpha",
        normalized_surface="黑色",
        raw_surface="黑色",
        ctx=ctx_no_r65,
    )
    assert ok_c is True and primary_c == "other_attr_concept"


def test_phase_c_target_options_deterministic_and_bounded(tmp_path: Path) -> None:
    """Candidate target options are deterministic, <=8, scoped to attr+brand, <=5 surfaces each, and #1 populates suggestion."""
    lex_dir = _write_synthetic_lexicon(tmp_path / "lex_rank")
    concepts_doc = json.loads((lex_dir / "concepts.json").read_text(encoding="utf-8"))

    # Add 10 more series concepts under brand_alpha (total 12+ reps) and 7 surfaces on series_alpha_star eq group
    for c in concepts_doc["concepts"]:
        if c["concept_id"] == "series_alpha_star":
            c["synonym_entries"].extend(
                [
                    {"surface": "星耀一", "normalized_key": "星耀一"},
                    {"surface": "星耀二", "normalized_key": "星耀二"},
                    {"surface": "星耀三", "normalized_key": "星耀三"},
                    {"surface": "星耀四", "normalized_key": "星耀四"},
                ]
            )
    for i in range(1, 11):
        concepts_doc["concepts"].append(
            {
                "concept_id": f"series_alpha_extra_{i:02d}",
                "canonical_name": f"星途{i:02d}" if i != 9 else "极光航线",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_alpha"],
                "requires_brand_scope": False,
                "export_global_key": True,
                "synonym_entries": [
                    {
                        "surface": f"星途{i:02d}" if i != 9 else "极光航线",
                        "normalized_key": f"星途{i:02d}" if i != 9 else "极光航线",
                    }
                ],
            }
        )
    (lex_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    files_meta = {
        fn: {"sha256": hashlib.sha256((lex_dir / fn).read_bytes()).hexdigest()}
        for fn in ("concepts.json", "open_value_rules.json", "normalization_and_rules.json", "equivalence.json")
    }
    (lex_dir / "manifest.json").write_text(
        json.dumps({"version": concepts_doc["version"], "files": files_meta}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    store = ProductIntelStore(tmp_path / "store_rank")
    bundle = _build_synthetic_bundle(lex_dir)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    _snap_rk, rel = build_m2_candidate_release(
        release_id="rel_rank_v1",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        allowed_equivalence_exceptions=frozenset({("shape_rect_a", "shape_rect_b")}),
        profile=compiled,
    )

    # 1. Literal / pinyin overlap ranks series_alpha_star #1, strictly <=8 options, <=5 surfaces each, brand+attr scoped
    opts_1 = build_candidate_target_options(
        m2_release=rel,
        attr_code="series",
        brand_scope="brand_alpha",
        normalized_surface="兴耀",  # homophone pinyin of 星耀 (xingyao)
        raw_surface="兴耀",
        representative_samples=[],
        compiled=compiled,
        max_options=DEFAULT_MAX_TARGET_OPTIONS,
    )
    opts_2 = build_candidate_target_options(
        m2_release=rel,
        attr_code="series",
        brand_scope="brand_alpha",
        normalized_surface="兴耀",
        raw_surface="兴耀",
        representative_samples=[],
        compiled=compiled,
        max_options=DEFAULT_MAX_TARGET_OPTIONS,
    )
    assert opts_1 == opts_2  # strictly deterministic
    assert len(opts_1) == 8 <= DEFAULT_MAX_TARGET_OPTIONS
    assert opts_1[0]["conceptId"] == "series_alpha_star"
    assert opts_1[0]["canonicalName"] == "星耀"
    for opt in opts_1:
        assert opt["conceptId"].startswith("series_alpha_")  # strictly same attr & same brand_alpha
        assert opt["canonicalName"]
        assert 1 <= len(opt["surfaces"]) <= 5  # capped at 5 even for eq group with 7+ surfaces

    # 2. Bilingual / English overlap folds Starlight into primary rep series_alpha_star
    opts_en = build_candidate_target_options(
        m2_release=rel,
        attr_code="series",
        brand_scope="brand_alpha",
        normalized_surface="starlight mini",
        raw_surface="Starlight Mini",
        representative_samples=[],
        compiled=compiled,
    )
    assert len(opts_en) <= 8
    assert opts_en[0]["conceptId"] == "series_alpha_star"

    # 3. Sample co-occurrence (matchedSeriesConceptId + title snippet) ranks series_alpha_extra_09 #1
    opts_co = build_candidate_target_options(
        m2_release=rel,
        attr_code="series",
        brand_scope="brand_alpha",
        normalized_surface="小极光",
        raw_surface="小极光",
        representative_samples=[
            {
                "matchedSeriesConceptId": "series_alpha_extra_09",
                "fieldSnippets": {"title": "星辉 极光航线 小极光 手提包"},
            },
            {
                "matchedSeriesConceptId": "series_alpha_extra_09",
                "fieldSnippets": {"title": "星辉 极光航线 限定小极光"},
            },
        ],
        compiled=compiled,
    )
    assert len(opts_co) <= 8
    assert opts_co[0]["conceptId"] == "series_alpha_extra_09"
    assert opts_co[0]["canonicalName"] == "极光航线"

    # 4. Mining writes top-1 into suggestedTargetConceptId
    recs = [
        {"id": "rk_1", "datasetName": "ds_synth_b", "payload": {"title": "星辉 兴耀 手提包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "兴耀"}},
        {"id": "rk_2", "datasetName": "ds_synth_b", "payload": {"title": "星辉 兴耀 托特包", "category_name": "箱包", "brand_name": "星辉", "series_other_name": "兴耀"}},
    ]
    allow_ids = [r["id"] for r in recs]
    allow_path = tmp_path / "rk_allow.json"
    allow_path.write_text(
        json.dumps(
            {
                "schema_version": "allowed-ids-v1",
                "allowed_count": len(allow_ids),
                "sha256": compute_record_ids_sha256(allow_ids),
                "record_ids": allow_ids,
            }
        ),
        encoding="utf-8",
    )
    mine_candidates_from_records(
        store,
        compiled=compiled,
        allowlist=load_and_verify_allowlist(allow_path),
        records=recs,
        batch_id="batch_rk",
        m2_release=rel,
        min_distinct_items=2,
        workers=1,
    )
    listed = store.list_review_candidates(profile_id=profile["id"], batch_id="batch_rk")["candidates"]
    cand = next(c for c in listed if c["normalizedSurface"] == "兴耀")
    assert cand["suggestedTargetConceptId"] == "series_alpha_star"
    assert cand["suggestedTargetName"] == "星耀"
    store.close()


def test_phase_c_vote_prompt_schema_fenced_json_and_truncation_retry(tmp_path: Path) -> None:
    """9B uses max_tokens=1024 & compact 5-field Chinese prompt; fenced JSON parses; truncation retries once with 2x max_tokens."""
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]
    _snap_retry, rel = build_m2_candidate_release(
        release_id="rel_retry_v1",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        allowed_equivalence_exceptions=frozenset({("shape_rect_a", "shape_rect_b")}),
        profile=compiled,
    )

    # Direct unit test of fenced JSON + trailing text parsing
    fenced_raw = (
        "```json\n"
        '{"action":"approve_alias","target_concept_id":"series_alpha_star","brand_scope":"brand_alpha",'
        '"evidence_quotes":["q1","q2","q3","q4"],"reason":"样本支持星耀俗称"}\n'
        "```\n这是额外说明，不应破坏解析。"
    )
    parsed = parse_vote_response_json(fenced_raw)
    assert parsed["action"] == "approve_alias"
    assert parsed["target_concept_id"] == "series_alpha_star"
    assert parsed["brand_scope"] == "brand_alpha"
    assert len(parsed["evidence_quotes"]) == 3  # capped at <=3
    with pytest.raises(VoteJsonParseError):
        parse_vote_response_json('{"action":"reject","reason":"理由写得太长被截断了')

    # Seed 3 candidates for generate_vote_requests + mock HTTP execution
    now = "2026-12-14T00:00:00Z"
    with closing(store._connect()) as conn, conn:
        for cid, surf in [("cand_fence", "小星耀"), ("cand_retry_ok", "星耀迷"), ("cand_retry_fail", "星耀断")]:
            conn.execute(
                """
                INSERT INTO pi_v4_review_candidate (
                    id, profile_id, batch_id, attr_code, brand_scope, normalized_surface,
                    raw_surface, candidate_kind, distinct_item_count,
                    representative_samples_json, vote_status, review_status,
                    applicable_categories_json, allowed_fields_json,
                    created_at, updated_at
                ) VALUES (?, ?, 'b_retry', 'series', 'brand_alpha', ?, ?, 'nickname_clue', 5, ?, 'pending', 'pending', '["箱包"]', '["series_other_name"]', ?, ?)
                """,
                (
                    cid,
                    pid,
                    surf,
                    surf,
                    json.dumps(
                        [
                            {
                                "sourceField": "series_other_name",
                                "span": surf,
                                "fieldSnippets": {"title": f"星辉 {surf} 手提包"},
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    now,
                    now,
                ),
            )

    req_9b = tmp_path / "retry_req_9b.jsonl"
    req_4b = tmp_path / "retry_req_4b.jsonl"
    gen_rep = generate_vote_requests(
        store,
        profile_id=pid,
        m2_release=rel,
        compiled=compiled,
        batch_id="b_retry",
        out_9b_path=req_9b,
        out_4b_path=req_4b,
    )
    assert gen_rep["candidateCount"] == 3
    retry_reqs_9b = [json.loads(ln) for ln in req_9b.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(retry_reqs_9b) == 3
    for r in retry_reqs_9b:
        payload = r["payload"]
        assert_pure_text_vote_payload(payload)
        assert payload["max_tokens"] == DEFAULT_MAX_TOKENS_9B == 1024
        schema_props = payload["response_format"]["json_schema"]["schema"]["properties"]
        assert set(schema_props.keys()) == {
            "action",
            "target_concept_id",
            "brand_scope",
            "evidence_quotes",
            "reason",
        }
        sys_msg = payload["messages"][0]["content"]
        assert "批准" in sys_msg and "驳回" in sys_msg
        user_obj = json.loads(payload["messages"][1]["content"])
        assert len(user_obj["target_options"]) <= 8
        for opt in user_obj["target_options"]:
            assert len(opt["surfaces"]) <= 5

    # Mock HTTP transport:
    # - cand_fence: returns fenced JSON on attempt 1
    # - cand_retry_ok: returns truncated JSON on attempt 1 (max_tokens=1024), valid JSON on attempt 2 (max_tokens=2048)
    # - cand_retry_fail: returns truncated JSON on both attempts
    attempts_by_surface: dict[str, list[int]] = {}

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert_pure_text_vote_payload(body)
        user_obj = json.loads(body["messages"][1]["content"])
        surf = user_obj["candidate"]["raw_surface"]
        mt = int(body["max_tokens"])
        attempts_by_surface.setdefault(surf, []).append(mt)
        att_n = len(attempts_by_surface[surf])

        if surf == "小星耀":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": "```json\n"
                                + json.dumps(
                                    {
                                        "action": "approve_alias",
                                        "target_concept_id": "series_alpha_star",
                                        "brand_scope": "brand_alpha",
                                        "evidence_quotes": ["星辉 小星耀 手提包"],
                                        "reason": "该品牌下通行俗称",
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n```"
                            },
                        }
                    ]
                },
            )
        if surf == "星耀迷":
            if att_n == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"content": '{"action":"approve_alias","target_concept_id":"series_alpha_star","reason":"截断了'},
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "action": "approve_alias",
                                        "target_concept_id": "series_alpha_star",
                                        "brand_scope": "brand_alpha",
                                        "evidence_quotes": ["星辉 星耀迷 手提包"],
                                        "reason": "重试后解析成功",
                                    },
                                    ensure_ascii=False,
                                )
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": '{"action":"reject","reason":"永远被截断'},
                    }
                ]
            },
        )

    out_votes = tmp_path / "retry_votes_9b.jsonl"
    exec_rep = asyncio.run(
        execute_vote_requests_jsonl(
            requests_path=req_9b,
            out_votes_path=out_votes,
            base_url="http://mock-vote.local/v1",
            concurrency=2,
            transport=httpx.MockTransport(_mock_handler),
        )
    )
    assert exec_rep["okCount"] == 2
    assert exec_rep["failedCount"] == 1
    assert exec_rep["retriedCount"] == 2
    assert exec_rep["retryRecoveredCount"] == 1
    assert attempts_by_surface["小星耀"] == [1024]
    assert attempts_by_surface["星耀迷"] == [1024, 2048]
    assert attempts_by_surface["星耀断"] == [1024, 2048]

    votes_by_id = {
        json.loads(ln)["candidateId"]: json.loads(ln)
        for ln in out_votes.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    assert votes_by_id["cand_fence"]["status"] == "ok"
    assert votes_by_id["cand_fence"]["retriedForTruncation"] is False
    assert votes_by_id["cand_retry_ok"]["status"] == "ok"
    assert votes_by_id["cand_retry_ok"]["retriedForTruncation"] is True
    assert votes_by_id["cand_retry_ok"]["vote"]["target_concept_id"] == "series_alpha_star"
    assert votes_by_id["cand_retry_fail"]["status"] == "failed"
    assert votes_by_id["cand_retry_fail"]["retriedForTruncation"] is True
    store.close()


def test_phase_c_adjudication_core_fields_and_cpu_context(tmp_path: Path) -> None:
    """Adjudication agrees on double-reject regardless of secondary fields, agrees on same core approve, and limits disagree reasons."""
    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    _snap_adj, rel = build_m2_candidate_release(
        release_id="rel_adj_v1",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        allowed_equivalence_exceptions=frozenset({("shape_rect_a", "shape_rect_b")}),
        profile=compiled,
    )

    cand_series = {
        "id": "c_series",
        "attrCode": "series",
        "brandScope": "brand_alpha",
        "normalizedSurface": "小星耀",
        "rawSurface": "小星耀",
        "applicableCategories": ["箱包"],
        "allowedFields": ["series_other_name"],
        "representativeSamples": [{"category": "箱包", "sourceField": "series_other_name"}],
    }
    cand_color = {
        "id": "c_color",
        "attrCode": "color",
        "brandScope": "",
        "normalizedSurface": "墨黑",
        "rawSurface": "墨黑",
        "applicableCategories": ["箱包", "腕表"],
        "allowedFields": ["title"],
        "representativeSamples": [
            {"category": "箱包", "sourceField": "title"},
            {"category": "腕表", "sourceField": "title"},
        ],
    }

    # 1. Double reject with totally different secondary fields (and even different target_concept_id) -> agree(reject)
    st, det = adjudicate_vote_pair(
        candidate=cand_series,
        vote_9b_raw={
            "status": "ok",
            "vote": {
                "action": "reject",
                "target_concept_id": "series_alpha_star",
                "brand_scope": "brand_alpha",
                "applicable_categories": ["箱包"],
                "allowed_fields": ["title"],
                "brand_only": True,
                "reason": "泛词",
            },
        },
        vote_4b_raw={
            "status": "ok",
            "vote": {
                "action": "reject",
                "target_concept_id": None,
                "brand_scope": "",
                "applicable_categories": ["腕表"],
                "allowed_fields": ["series_name"],
                "brand_only": False,
                "reason": "非俗称",
            },
        },
        m2_release=rel,
        compiled=compiled,
    )
    assert st == "agree"
    assert det["agreedAction"] == "reject"
    assert det["agreedBrandOnly"] is True  # derived from CPU context (brand_alpha)
    assert det["agreedApplicableCategories"] == ["箱包"]
    assert det["agreedAllowedFields"] == ["series_other_name"]

    # 2. Double approve for equivalent target IDs with differing secondary fields -> agree(approve_alias) + CPU context
    st_app, det_app = adjudicate_vote_pair(
        candidate=cand_series,
        vote_9b_raw={
            "status": "ok",
            "vote": {
                "action": "approve_alias",
                "target_concept_id": "series_alpha_star",
                "brand_scope": "brand_alpha",
                "applicable_categories": ["腕表"],
                "allowed_fields": ["title"],
                "brand_only": False,
                "reason": "一致",
            },
        },
        vote_4b_raw={
            "status": "ok",
            "vote": {
                "action": "approve_alias",
                "target_concept_id": "series_alpha_star_en",  # folds to series_alpha_star
                "brand_scope": "brand_alpha",
                "applicable_categories": [],
                "allowed_fields": [],
                "brand_only": True,
                "reason": "一致",
            },
        },
        m2_release=rel,
        compiled=compiled,
    )
    assert st_app == "agree"
    assert det_app["agreedAction"] == "approve_alias"
    assert det_app["agreedTargetConceptId"] == "series_alpha_star"
    assert det_app["agreedBrandOnly"] is True
    assert det_app["agreedApplicableCategories"] == ["箱包"]
    assert det_app["agreedAllowedFields"] == ["series_other_name"]

    # Brandless attribute -> brand_only=False via CPU context
    st_col, det_col = adjudicate_vote_pair(
        candidate=cand_color,
        vote_9b_raw={"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "color_black", "brand_scope": ""}},
        vote_4b_raw={"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "color_black", "brand_scope": ""}},
        m2_release=rel,
        compiled=compiled,
    )
    assert st_col == "agree"
    assert det_col["agreedBrandOnly"] is False
    assert det_col["agreedApplicableCategories"] == sorted(["腕表", "箱包"])

    # 3. Action mismatch -> disagree with only action reason
    st_act, det_act = adjudicate_vote_pair(
        candidate=cand_series,
        vote_9b_raw={"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star", "brand_scope": "brand_alpha"}},
        vote_4b_raw={"status": "ok", "vote": {"action": "reject", "target_concept_id": None, "brand_scope": "brand_alpha"}},
        m2_release=rel,
        compiled=compiled,
    )
    assert st_act == "disagree"
    assert len(det_act["reasons"]) == 1 and det_act["reasons"][0].startswith("action:")

    # 4. Target mismatch with differing secondary fields -> disagree with ONLY target reason
    st_tgt, det_tgt = adjudicate_vote_pair(
        candidate=cand_series,
        vote_9b_raw={
            "status": "ok",
            "vote": {
                "action": "approve_alias",
                "target_concept_id": "series_alpha_star",
                "brand_scope": "brand_alpha",
                "applicable_categories": ["箱包"],
                "allowed_fields": ["title"],
                "brand_only": True,
            },
        },
        vote_4b_raw={
            "status": "ok",
            "vote": {
                "action": "approve_alias",
                "target_concept_id": "series_alpha_orbit",
                "brand_scope": "brand_alpha",
                "applicable_categories": ["腕表"],
                "allowed_fields": ["series_name"],
                "brand_only": False,
            },
        },
        m2_release=rel,
        compiled=compiled,
    )
    assert st_tgt == "disagree"
    assert all(r.startswith("target:") for r in det_tgt["reasons"]), det_tgt["reasons"]

    # 5. Brand scope mismatch -> disagree with ONLY brand_scope (and target if different) reasons
    st_br, det_br = adjudicate_vote_pair(
        candidate=cand_series,
        vote_9b_raw={"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star", "brand_scope": "brand_alpha"}},
        vote_4b_raw={"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star", "brand_scope": "brand_beta"}},
        m2_release=rel,
        compiled=compiled,
    )
    assert st_br == "disagree"
    assert len(det_br["reasons"]) == 1 and det_br["reasons"][0].startswith("brand_scope:"), det_br["reasons"]
    store.close()


def test_phase_c_review_tables_sections_sorting_and_batch_decisions_cli(tmp_path: Path) -> None:
    """Review tables export 5 ordered sections sorted desc by distinctItemCount + ready-to-submit batch decisions JSON."""
    import scripts.v4_review_cli as review_cli

    store, profile, compiled, lex_dir = _setup_synth_env(tmp_path)
    pid = profile["id"]
    rel_path = tmp_path / "rel_tbl.json"
    rel_snap, _rel = build_m2_candidate_release(
        release_id="rel_tbl_v1",
        lexicon_dir=lex_dir,
        equivalence_path=lex_dir / "equivalence.json",
        allowed_equivalence_exceptions=frozenset({("shape_rect_a", "shape_rect_b")}),
        profile=compiled,
    )
    rel_path.write_text(json.dumps(rel_snap, ensure_ascii=False, indent=2), encoding="utf-8")

    now = "2026-12-14T00:00:00Z"
    rows_to_insert = [
        # 1. agreeApprove (15, 40)
        ("tbl_aa_low", "series", "brand_alpha", "星耀小号", 15, "agree", {"agreedAction": "approve_alias", "agreedTargetConceptId": "series_alpha_star", "agreedTargetCanonicalName": "星耀", "agreedRuleKind": "nickname", "agreedApplicableCategories": ["箱包"], "agreedAllowedFields": ["series_other_name"], "agreedBrandOnly": True}, "series_alpha_star", "星耀", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}, {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}),
        ("tbl_aa_high", "color", "", "炭黑", 40, "agree", {"agreedAction": "approve_alias", "agreedTargetConceptId": "color_black", "agreedTargetCanonicalName": "黑色", "agreedRuleKind": "synonym", "agreedApplicableCategories": ["箱包"], "agreedAllowedFields": ["title"], "agreedBrandOnly": False}, "color_black", "黑色", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "color_black"}}, {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "color_black"}}),
        # 2. agreeReject (5, 30)
        ("tbl_ar_low", "series", "brand_alpha", "潮流款", 5, "agree", {"agreedAction": "reject", "reasons": ["unanimous_reject"]}, None, None, {"status": "ok", "vote": {"action": "reject"}}, {"status": "ok", "vote": {"action": "reject"}}),
        ("tbl_ar_high", "series", "brand_alpha", "百搭款", 30, "agree", {"agreedAction": "reject", "reasons": ["unanimous_reject"]}, None, None, {"status": "ok", "vote": {"action": "reject"}}, {"status": "ok", "vote": {"action": "reject"}}),
        # 3. disagreeCore (8, 25)
        ("tbl_dc_low", "series", "brand_alpha", "星轨迷", 8, "disagree", {"reasons": ["target:series_alpha_star!=series_alpha_orbit"]}, "series_alpha_star", "星耀", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}, {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_orbit"}}),
        ("tbl_dc_high", "series", "brand_alpha", "新星云", 25, "disagree", {"reasons": ["action:approve_alias!=reject"]}, "series_alpha_star", "星耀", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}, {"status": "ok", "vote": {"action": "reject"}}),
        # 4. crossBrandOrMultiTarget (7, 20)
        ("tbl_cb_low", "series", "brand_alpha", "潮汐", 7, "disagree", {"reasons": ["cross_brand_confusion:other_brands=['brand_beta']"], "guardConflictType": "cross_brand_confusion"}, "series_alpha_star", "星耀", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}, {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_star"}}),
        ("tbl_cb_high", "series", "brand_alpha", "星云包", 20, "disagree", {"reasons": ["same_brand_multi_target:existing=['series_alpha_star']"], "guardConflictType": "same_brand_multi_target"}, "series_alpha_orbit", "轨道", {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_orbit"}}, {"status": "ok", "vote": {"action": "approve_alias", "target_concept_id": "series_alpha_orbit"}}),
        # 5. screenedOut (3, 50)
        ("tbl_so_low", "series", "brand_alpha", "40mm", 3, "screened_out", {"reasons": ["numeric_size_or_model_shape:case_diameter_mm"]}, None, None, None, None),
        ("tbl_so_high", "series", "brand_alpha", "黑色", 50, "screened_out", {"reasons": ["other_attr_concept:color"]}, None, None, None, None),
        # 6. other (abstain / failed)
        ("tbl_oth", "series", "brand_alpha", "待确认词", 11, "abstain", {"reasons": ["abstain:9b=abstain,4b=abstain"]}, None, None, {"status": "ok", "vote": {"action": "abstain"}}, {"status": "ok", "vote": {"action": "abstain"}}),
    ]

    with closing(store._connect()) as conn, conn:
        for cid, ac, bs, surf, cnt, vst, vdet, scid, sname, v9, v4 in rows_to_insert:
            samples = [
                {"sourceField": "title", "span": surf, "category": "箱包", "fieldSnippets": {"title": f"样本A {surf} 片段一"}},
                {"sourceField": "series_other_name", "span": surf, "category": "箱包", "fieldSnippets": {"series_other_name": f"样本B {surf} 片段二"}},
            ]
            conn.execute(
                """
                INSERT INTO pi_v4_review_candidate (
                    id, profile_id, batch_id, attr_code, brand_scope, normalized_surface,
                    raw_surface, candidate_kind, distinct_item_count,
                    representative_samples_json, vote_9b_json, vote_4b_json,
                    vote_status, vote_detail_json, review_status,
                    suggested_target_concept_id, suggested_target_name,
                    applicable_categories_json, allowed_fields_json,
                    created_at, updated_at
                ) VALUES (?, ?, 'b_tbl', ?, ?, ?, ?, 'nickname_clue', ?, ?, ?, ?, ?, ?, 'pending', ?, ?, '["箱包"]', '["title"]', ?, ?)
                """,
                (
                    cid,
                    pid,
                    ac,
                    bs,
                    surf,
                    surf,
                    cnt,
                    json.dumps(samples, ensure_ascii=False),
                    json.dumps(v9, ensure_ascii=False) if v9 is not None else None,
                    json.dumps(v4, ensure_ascii=False) if v4 is not None else None,
                    vst,
                    json.dumps(vdet, ensure_ascii=False),
                    scid,
                    sname,
                    now,
                    now,
                ),
            )
        store.refresh_candidate_sections(conn, pid, "b_tbl")

    out_json = tmp_path / "tbl_review.json"
    out_md = tmp_path / "tbl_review.md"
    out_dec = tmp_path / "tbl_review_decisions.json"
    rep = export_review_tables(
        store,
        profile_id=pid,
        batch_id="b_tbl",
        out_json_path=out_json,
        out_md_path=out_md,
        out_decisions_json_path=out_dec,
    )

    # Verify exact section partitioning & descending distinctItemCount sorting
    assert [c["id"] for c in rep["agreeApprove"]] == ["tbl_aa_high", "tbl_aa_low"]
    assert [c["id"] for c in rep["agreeReject"]] == ["tbl_ar_high", "tbl_ar_low"]
    assert [c["id"] for c in rep["disagreeCore"]] == ["tbl_dc_high", "tbl_dc_low"]
    assert [c["id"] for c in rep["crossBrandOrMultiTarget"]] == ["tbl_cb_high", "tbl_cb_low"]
    assert [c["id"] for c in rep["screenedOut"]] == ["tbl_so_high", "tbl_so_low"]
    assert [c["id"] for c in rep["other"]] == ["tbl_oth"]

    # Verify Markdown headers, ordering, columns, and representative sample snippets
    md = out_md.read_text(encoding="utf-8")
    sec_markers = [
        "## 1. 一致批准",
        "## 2. 一致驳回",
        "## 3. 分歧",
        "## 4. 跨品牌易混或同品牌多去向",
        "## 5. 预筛排除",
        "## 6. 弃权 / 失败 / 缺票 / 待投",
    ]
    positions = [md.index(m) for m in sec_markers]
    assert positions == sorted(positions)
    assert "| candidateId | 写法 | 品牌 | 属性 | 商品数 | 9B 票 | 4B 票 | 建议目标 | 代表样本片段 |" in md
    assert "样本A 炭黑 片段一" in md and "样本B 炭黑 片段二" in md

    # Verify exported batch decisions JSON can be submitted directly via CLI `decide --decisions-json`
    store.close()
    assert out_dec.is_file()
    rc = review_cli.main(
        [
            "decide",
            "--store-dir",
            str(store.data_dir),
            "--profile-id",
            pid,
            "--m2-release",
            str(rel_path),
            "--decisions-json",
            str(out_dec),
            "--operator",
            "main_agent",
            "--reason",
            "批量提交核对结果",
            "--idempotency-key",
            "tbl_batch_idem",
        ]
    )
    assert rc == 0

    check_store = ProductIntelStore(store.data_dir)
    all_cands = {
        c["id"]: c
        for c in check_store.list_review_candidates(profile_id=pid, batch_id="b_tbl", review_status="", limit=100)["candidates"]
    }
    assert all_cands["tbl_aa_high"]["reviewStatus"] == "approved"
    assert all_cands["tbl_aa_high"]["targetConceptId"] == "color_black"
    assert all_cands["tbl_aa_low"]["reviewStatus"] == "approved"
    assert all_cands["tbl_aa_low"]["targetConceptId"] == "series_alpha_star"
    assert all_cands["tbl_ar_high"]["reviewStatus"] == "rejected"
    assert all_cands["tbl_ar_low"]["reviewStatus"] == "rejected"
    assert all_cands["tbl_so_high"]["reviewStatus"] == "rejected"
    assert all_cands["tbl_so_low"]["reviewStatus"] == "rejected"
    # Disagreements & other remain pending for user review
    assert all_cands["tbl_dc_high"]["reviewStatus"] == "pending"
    assert all_cands["tbl_cb_high"]["reviewStatus"] == "pending"
    assert all_cands["tbl_oth"]["reviewStatus"] == "pending"
    check_store.close()
