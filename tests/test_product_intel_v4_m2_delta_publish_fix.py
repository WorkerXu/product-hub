"""Regression tests for M2 in-place delta publish/rollback pending-OOV discovery,
unified R9.1 format normalization, brand-scoped rules, multi-value absorption,
and explicit `--verify-equivalence` non-zero failure handling (§6.3).

All fixtures are strictly fictional (Velmont, Kestrel, Solara, Velmont纹理面料,
海雾星云, 云朵托特, 星轨计时, 秘境夜光).
"""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from product_intel.store import ProductIntelStore, ProfileMaintenanceError
from product_intel.v4_grouping import apply_v4_m2_grouping
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_lexicon import V4PublicLexicon
from product_intel.v4_m2_release import (
    KEY_ENCODING_VERSION,
    RELEASE_SCHEMA_VERSION,
    CompiledM2Release,
    compile_m2_release,
    load_m2_release,
)
from product_intel.v4_profile import CompiledV4Profile, import_v4_bundle_to_store
import product_intel.v4_review_release as review_release
from product_intel.v4_review_release import (
    ReviewEquivalenceError,
    publish_review_release,
    rollback_review_release,
    verify_release_equivalence_against_full_rebuild,
)
import scripts.v4_review_cli as v4_review_cli


# ----------------------------------------------------------------------
# Strictly fictional lexicon & V4 profile fixtures
# ----------------------------------------------------------------------


def _preview_args(store, pid, *, release_snapshot=None, target_release_id=None):
    base = store.get_profile_maintenance_state(pid)["activeReleaseId"]
    preview = review_release.preview_review_release(
        store,profile_id=pid,mode="rollback" if target_release_id else "publish",base_release_id=base,
        release_snapshot=release_snapshot,target_release_id=target_release_id)
    return dict(base_release_id=base,preview_fingerprint=preview["previewFingerprint"],
                idempotency_key=f"test-{preview['profileChangeSeq']}")



def _syn_entries(canonical: str, synonyms: list[str] | None = None) -> list[dict[str, Any]]:
    out = [{"surface": canonical, "normalized_key": canonical.lower().strip(), "is_canonical": True}]
    for s in synonyms or []:
        out.append({"surface": s, "normalized_key": s.lower().strip(), "is_canonical": False})
    return out


def _write_fictional_lexicon(lex_dir: Path) -> Path:
    lex_dir.mkdir(parents=True, exist_ok=True)
    concepts = {
        "version": "3.0.9-synth",
        "concepts": [
            # Categories
            {
                "concept_id": "cat_bag",
                "canonical_name": "箱包",
                "applicable_attrs": ["category"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("箱包"),
            },
            {
                "concept_id": "cat_watch",
                "canonical_name": "腕表",
                "applicable_attrs": ["category"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("腕表"),
            },
            {
                "concept_id": "cat_other",
                "canonical_name": "非主品类",
                "applicable_attrs": ["category"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("非主品类"),
            },
            # Fictional brands
            {
                "concept_id": "brand_velmont",
                "canonical_name": "Velmont",
                "applicable_attrs": ["brand"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("Velmont", ["维尔蒙"]),
            },
            {
                "concept_id": "brand_kestrel",
                "canonical_name": "Kestrel",
                "applicable_attrs": ["brand"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("Kestrel", ["凯斯卓"]),
            },
            {
                "concept_id": "brand_solara",
                "canonical_name": "Solara",
                "applicable_attrs": ["brand"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("Solara", ["索拉拉"]),
            },
            # Fictional series (brand-scoped)
            {
                "concept_id": "series_velmont_aurora",
                "canonical_name": "Aurora",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_velmont"],
                "requires_brand_scope": True,
                "export_global_key": False,
                "synonym_entries": _syn_entries("Aurora", ["极光"]),
            },
            {
                "concept_id": "series_kestrel_zephyr",
                "canonical_name": "Zephyr",
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "腕表"],
                "brand_scope": ["brand_kestrel"],
                "requires_brand_scope": True,
                "export_global_key": False,
                "synonym_entries": _syn_entries("Zephyr", ["微风"]),
            },
            # Fictional bag styles (shared unscoped group, allows brand-scoped alias)
            {
                "concept_id": "bag_style_tote",
                "canonical_name": "托特包",
                "applicable_attrs": ["bag_style"],
                "applicable_categories": ["箱包"],
                "synonym_entries": _syn_entries("托特包"),
            },
            {
                "concept_id": "bag_style_handbag",
                "canonical_name": "手提包",
                "applicable_attrs": ["bag_style"],
                "applicable_categories": ["箱包"],
                "synonym_entries": _syn_entries("手提包"),
            },
            # Fictional materials
            {
                "concept_id": "mat_fabric",
                "canonical_name": "织物",
                "applicable_attrs": ["material"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("织物", ["帆布"]),
            },
            {
                "concept_id": "mat_leather",
                "canonical_name": "皮革",
                "applicable_attrs": ["material"],
                "applicable_categories": ["*"],
                "synonym_entries": _syn_entries("皮革", ["牛皮"]),
            },
            # Fictional watch multi-value functions
            {
                "concept_id": "func_date",
                "canonical_name": "日期显示",
                "applicable_attrs": ["functions"],
                "applicable_categories": ["腕表"],
                "synonym_entries": _syn_entries("日期显示", ["日历"]),
            },
            {
                "concept_id": "func_chrono",
                "canonical_name": "计时",
                "applicable_attrs": ["functions"],
                "applicable_categories": ["腕表"],
                "synonym_entries": _syn_entries("计时", ["码表"]),
            },
            {
                "concept_id": "func_moon",
                "canonical_name": "月相",
                "applicable_attrs": ["functions"],
                "applicable_categories": ["腕表"],
                "synonym_entries": _syn_entries("月相"),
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
            }
        }
    }
    norm_rules = {
        "version": "3.0.9-synth",
        "normalization_algorithm": {
            "rule_id": "R9.1",
            "punct_map": {"（": "(", "）": ")", "／": "/", "－": "-"},
            "trad_to_simp_map": {"紋": "纹", "織": "织", "計": "计", "時": "时", "霧": "雾", "雲": "云"},
            "tm_sentinel": "U+E000",
            "test_vectors": [
                {"a": "Velmont纹理面料", "b": "Velmont 纹理面料", "expected_equal": True},
                {"a": "Ｖｅｌｍｏｎｔ　紋理面料", "b": "velmont纹理面料", "expected_equal": True},
            ],
        },
        "rules": [
            {"rule_id": "R3.2", "params": {"placeholders": ["未知", "暂无", "n/a", "-"]}},
            {
                "rule_id": "R2.2",
                "params": {
                    "attr_matrix": {
                        "箱包": {
                            "all": ["brand", "series", "bag_style", "material", "model_code"],
                            "image_allowed": ["bag_style"],
                        },
                        "腕表": {
                            "all": ["brand", "series", "material", "functions", "model_code"],
                            "image_allowed": [],
                        },
                    }
                },
            },
        ],
    }

    (lex_dir / "concepts.json").write_text(json.dumps(concepts, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "open_value_rules.json").write_text(json.dumps(open_rules, ensure_ascii=False, indent=2), encoding="utf-8")
    (lex_dir / "normalization_and_rules.json").write_text(json.dumps(norm_rules, ensure_ascii=False, indent=2), encoding="utf-8")

    files_meta = {}
    for fn in ("concepts.json", "open_value_rules.json", "normalization_and_rules.json"):
        files_meta[fn] = {"sha256": hashlib.sha256((lex_dir / fn).read_bytes()).hexdigest()}
    manifest = {"version": "3.0.9-synth", "files": files_meta}
    (lex_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return lex_dir


def _build_fictional_bundle(lex_dir: Path) -> dict[str, Any]:
    return {
        "schemaVersion": "v4.1",
        "profile": {"name": "虚构差额发布回归方案", "description": "虚构夹具", "discoverUndiscovered": False},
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
                "datasetName": "ds_fictional",
                "ruleId": None,
                "textFields": [
                    "title",
                    "category_name",
                    "brand_name",
                    "series_name",
                    "material_name",
                    "style_name",
                    "functions_text",
                ],
                "imageFields": [],
                "fieldContracts": {
                    "nestedMapFields": [],
                    "labeledTextFields": ["material_name", "functions_text"],
                    "descriptiveTextFields": ["title"],
                    "structuredPriority": "medium",
                    "sourceCategoryTrust": "clue_only",
                    "brandFields": ["brand_name"],
                    "seriesFields": ["series_name"],
                    "modelFields": ["model"],
                },
            }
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
                        "saleObjectTerms": {"箱包": ["手提包", "托特包"], "腕表": ["腕表", "手表"]},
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
                "sourceFieldHints": ["series_name"],
                "groupingConfig": {"granularity": "entity"},
            },
            {
                "code": "material",
                "label": "主材质",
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
                        "sourceFieldHints": ["style_name"],
                        "groupingConfig": {"granularity": "coarse"},
                    }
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
                        "code": "functions",
                        "label": "功能",
                        "valueType": "enum",
                        "multiValue": True,
                        "groupingMode": "exact_dict",
                        "extractionStrategy": "standard_guided",
                        "sourceFieldHints": ["functions_text"],
                        "groupingConfig": {"granularity": "multi_atomic"},
                    }
                ],
            },
            {
                "name": "非主品类",
                "routeAttrCode": "category",
                "routeCanonicalName": "非主品类",
                "sortOrder": 3,
                "terminal": True,
                "attributes": [],
            },
        ],
    }


def _make_release_doc(
    lex: V4PublicLexicon,
    *,
    release_id: str,
    approved_rules: list[dict[str, Any]],
    parent_release_id: str | None = None,
) -> dict[str, Any]:
    return {
        "schemaVersion": RELEASE_SCHEMA_VERSION,
        "releaseId": release_id,
        "parentReleaseId": parent_release_id,
        "keyEncodingVersion": KEY_ENCODING_VERSION,
        "lexiconDir": str(lex.bundle_dir),
        "lexiconVersion": lex.version,
        "lexiconManifestSha256": lex.manifest_sha256,
        "approvedRules": approved_rules,
        "declaredGroups": [],
    }


def _setup_store_and_base(
    tmp_path: Path,
) -> tuple[ProductIntelStore, str, CompiledV4Profile, V4PublicLexicon, CompiledM2Release]:
    lex_dir = _write_fictional_lexicon(tmp_path / "lex")
    lex = V4PublicLexicon(lex_dir, verify_sha256=True)
    bundle = _build_fictional_bundle(lex_dir)
    store = ProductIntelStore(tmp_path / "store")
    prof, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    base_doc = _make_release_doc(lex, release_id="rel_base_v0", approved_rules=[])
    base_rel = compile_m2_release(base_doc, lexicon=lex, profile=compiled)
    return store, prof["id"], compiled, lex, base_rel


def _seed_items(
    store: ProductIntelStore,
    *,
    profile_id: str,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    items: list[dict[str, Any]],
) -> None:
    binding = compiled.bindings_by_dataset.get("ds_fictional")
    chunk_entries: list[dict[str, Any]] = []
    for it in items:
        grouped = apply_v4_m2_grouping(
            compiled=compiled,
            m2_release=m2_release,
            item_result=it["result"],
            field_texts=it["fieldTexts"],
            binding=binding,
        )
        chunk_entries.append(
            {
                "result": grouped,
                "fieldTexts": it["fieldTexts"],
                "images": [],
                "inputText": " ".join(str(v) for v in it["fieldTexts"].values() if v),
                "sourceRevision": "rev_1",
                "itemKey": f"ds_fictional:{it['result']['recordId']}",
            }
        )
    commit_v4_chunk(
        store,
        profile_id=profile_id,
        profile_version=compiled.profile_version,
        items=chunk_entries,
        m2_release=m2_release,
        compact_trace=True,
        seed_declared_groups=True,
    )


def _brand_slot(cid: str, label: str) -> dict[str, Any]:
    return {
        "code": "brand",
        "status": "ok",
        "value": label,
        "rawValue": label,
        "conceptId": cid,
        "source": "structured",
        "sourceField": "brand_name",
        "span": label,
    }


def _missing_slot(code: str) -> dict[str, Any]:
    return {
        "code": code,
        "status": "missing",
        "rawValue": None,
        "value": None,
        "values": [],
        "parsedValue": None,
        "source": "none",
        "sourceField": "",
        "span": "",
    }


# ----------------------------------------------------------------------
# 1. Pending OOV absorbed by new alias with whitespace / fullwidth / case /
#    trad-simp format variants AND narrowed category/field pending suppression
# ----------------------------------------------------------------------


def test_delta_publish_absorbs_pending_oov_format_variants_and_rollback(tmp_path: Path) -> None:
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        # Three items whose material OOVs differ only in whitespace, fullwidth, case, and trad/simp,
        # plus one control item whose material is already matched to mat_leather.
        seed_rows = [
            {
                "result": {
                    "recordId": "mat_1_nospace",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "Velmont纹理面料",
                            # Deliberately non-canonical stored normalizedSurface (with uppercase/space)
                            # to verify unified R9.1 normalization in BOTH delta discovery & grouping!
                            "normalizedSurface": "Velmont纹理面料",
                            "span": "Velmont纹理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "h1",
                },
                # Notice bound field uses a different cleaned wrapper so bound-field substring alone wouldn't match
                "fieldTexts": {
                    "brand_name": "Velmont",
                    "material_name": "Velmont专属纹理面料",
                    "title": "Velmont 手提包",
                },
            },
            {
                "result": {
                    "recordId": "mat_2_fullwidth",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "ＶＥＬＭＯＮＴ　纹理面料",
                            "normalizedSurface": "ＶＥＬＭＯＮＴ　纹理面料",
                            "span": "ＶＥＬＭＯＮＴ　纹理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "h2",
                },
                "fieldTexts": {
                    "brand_name": "Velmont",
                    "material_name": "ＶＥＬＭＯＮＴ　纹理面料",
                    "title": "Velmont 托特包",
                },
            },
            {
                "result": {
                    "recordId": "mat_3_case_trad",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_solara", "Solara"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "velmont 紋理面料",
                            "normalizedSurface": "",  # missing normalizedSurface falls back to R9.1(rawValue)
                            "span": "velmont 紋理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "h3",
                },
                "fieldTexts": {
                    "brand_name": "Solara",
                    "material_name": "velmont 紋理面料",
                    "title": "Solara 手提包",
                },
            },
            {
                "result": {
                    "recordId": "mat_4_control",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_solara", "Solara"),
                        "material": {
                            "code": "material",
                            "status": "ok",
                            "value": "皮革",
                            "rawValue": "皮革",
                            "conceptId": "mat_leather",
                            "source": "structured",
                            "sourceField": "material_name",
                            "span": "皮革",
                        },
                    },
                    "groups": {},
                    "oovEvidences": [],
                    "contentHash": "h4",
                },
                "fieldTexts": {"brand_name": "Solara", "material_name": "皮革", "title": "Solara 皮革手提包"},
            },
        ]
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=seed_rows)

        # Verify all 3 OOV format variants collapsed into ONE pending material group (hitCount=3)
        base_mat_groups = store.list_groups(profile_id=pid, attr_code="material")
        pend_groups = [g for g in base_mat_groups if g["status"] == "pending"]
        assert len(pend_groups) == 1
        assert pend_groups[0]["hitCount"] == 3

        # Simulate a legacy DB row where pi_attr_aliases.normalized_alias still had an un-normalized space
        # to guarantee pending-alias format-normalized sweep catches it too.
        with store._lock, closing(store._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE pi_attr_aliases
                SET normalized_alias = 'Velmont 纹理面料'
                WHERE profile_id = ? AND attr_code = 'material' AND rule_kind = 'pending_oov'
                """,
                (pid,),
            )

        # Candidate release adds "Velmont 纹理面料" (with space) -> mat_fabric
        cand_doc = _make_release_doc(
            lex,
            release_id="rel_cand_mat_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_velmont_fabric",
                    "attrCode": "material",
                    "surface": "Velmont 纹理面料",
                    "ruleKind": "synonym",
                    "brandScope": "",
                    "targetConceptId": "mat_fabric",
                    "applicableCategories": [],
                    "allowedFields": [],
                }
            ],
        )
        cand_path = tmp_path / "cand_mat.json"
        cand_path.write_text(json.dumps(cand_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        pub_report_path = tmp_path / "pub_report.json"

        rc_pub = v4_review_cli.main(
            [
                "publish",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-json",
                str(cand_path),
                "--operator",
                "tester",
                "--reason",
                "absorb format-variant pending material",
                "--out-report",
                str(pub_report_path),
            ]
        )
        assert rc_pub == 0
        pub_rep = json.loads(pub_report_path.read_text(encoding="utf-8"))
        assert pub_rep["verificationFailed"] is False
        assert pub_rep["equivalenceCheck"]["equivalent"] is True, pub_rep["equivalenceCheck"]["diffs"]
        assert pub_rep["equivalenceCheck"]["diffCount"] == 0
        assert pub_rep["actuallyChangedItems"] == 3

        # All 3 items moved into mat_fabric, 0 pending material groups remain
        after_mat_groups = store.list_groups(profile_id=pid, attr_code="material")
        assert [g for g in after_mat_groups if g["status"] == "pending"] == []
        fabric_grp = [g for g in after_mat_groups if g["canonicalName"] == "织物"]
        assert len(fabric_grp) == 1 and fabric_grp[0]["hitCount"] == 3

        # Rollback via CLI with --verify-equivalence restores exact base pending state
        rb_report_path = tmp_path / "rb_report.json"
        rc_rb = v4_review_cli.main(
            [
                "rollback",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-id",
                base_rel.release_id,
                "--operator",
                "tester",
                "--reason",
                "rollback to base",
                "--out-report",
                str(rb_report_path),
            ]
        )
        assert rc_rb == 0
        rb_rep = json.loads(rb_report_path.read_text(encoding="utf-8"))
        assert rb_rep["verificationFailed"] is False
        assert rb_rep["equivalenceCheck"]["equivalent"] is True, rb_rep["equivalenceCheck"]["diffs"]
        assert rb_rep["equivalenceCheck"]["diffCount"] == 0
        rb_pend = [g for g in store.list_groups(profile_id=pid, attr_code="material") if g["status"] == "pending"]
        assert len(rb_pend) == 1 and rb_pend[0]["hitCount"] == 3
    finally:
        store.close()


def test_delta_publish_and_rollback_with_narrowed_rule_over_pending_oov(tmp_path: Path) -> None:
    """Reproduces the exact real-drill diffCount=3 scenario: a new rule with narrowed
    applicableCategories/allowedFields touches pending OOVs in other categories or fields."""
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        seed_rows = [
            # Matches narrowed rule (箱包 + material_name) -> absorbed into mat_fabric
            {
                "result": {
                    "recordId": "nar_1_match",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "Velmont纹理面料",
                            "normalizedSurface": "velmont纹理面料",
                            "span": "Velmont纹理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "hn1",
                },
                "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": "Velmont 手提包"},
            },
            # Different category (腕表, outside applicableCategories=["箱包"]) -> pending MUST be suppressed!
            {
                "result": {
                    "recordId": "nar_2_other_cat",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "腕表",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "Velmont纹理面料",
                            "normalizedSurface": "velmont纹理面料",
                            "span": "Velmont纹理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "hn2",
                },
                "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": "Velmont 腕表"},
            },
            # Different field (title, outside allowedFields=["material_name"]) -> pending MUST be suppressed!
            {
                "result": {
                    "recordId": "nar_3_other_field",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "Velmont纹理面料",
                            "normalizedSurface": "velmont纹理面料",
                            "span": "Velmont纹理面料",
                            "source": "text",
                            "sourceField": "title",
                        }
                    ],
                    "contentHash": "hn3",
                },
                "fieldTexts": {"brand_name": "Velmont", "title": "Velmont纹理面料 手提包"},
            },
        ]
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=seed_rows)

        assert [g["hitCount"] for g in store.list_groups(profile_id=pid, attr_code="material") if g["status"] == "pending"] == [3]

        # Narrowed rule with space difference in surface
        cand_doc = _make_release_doc(
            lex,
            release_id="rel_cand_narrow_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_velmont_narrow",
                    "attrCode": "material",
                    "surface": "Velmont 纹理面料",
                    "ruleKind": "synonym",
                    "brandScope": "",
                    "targetConceptId": "mat_fabric",
                    "applicableCategories": ["箱包"],
                    "allowedFields": ["material_name"],
                }
            ],
        )

        pub_rep = publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=cand_doc),
            release_snapshot=cand_doc,
            operator="tester",
            reason="publish narrowed material rule",
        )
        assert pub_rep["verificationFailed"] is False
        assert pub_rep["equivalenceCheck"]["equivalent"] is True, pub_rep["equivalenceCheck"]["diffs"]
        assert pub_rep["equivalenceCheck"]["diffCount"] == 0
        assert pub_rep["actuallyChangedItems"] == 3

        # Only nar_1_match is in mat_fabric; pending group is gone cleanly
        mat_groups = store.list_groups(profile_id=pid, attr_code="material")
        assert [g for g in mat_groups if g["status"] == "pending"] == []
        assert len(mat_groups) == 1 and mat_groups[0]["canonicalName"] == "织物" and mat_groups[0]["hitCount"] == 1

        # Rollback MUST restore ALL 3 items (including nar_2_other_cat & nar_3_other_field that had NO observation under cand!)
        rb_rep = rollback_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, target_release_id=base_rel.release_id),
            target_release_id=base_rel.release_id,
            operator="tester",
            reason="rollback narrowed rule",
        )
        assert rb_rep["verificationFailed"] is False
        assert rb_rep["equivalenceCheck"]["equivalent"] is True, rb_rep["equivalenceCheck"]["diffs"]
        assert rb_rep["equivalenceCheck"]["diffCount"] == 0
        rb_pend = [g for g in store.list_groups(profile_id=pid, attr_code="material") if g["status"] == "pending"]
        assert len(rb_pend) == 1 and rb_pend[0]["hitCount"] == 3
    finally:
        store.close()


# ----------------------------------------------------------------------
# 2. Brand-scoped nickname absorbs pending series (and shared bag_style)
#    ONLY for matching brand; other brand with identical surface is untouched
# ----------------------------------------------------------------------


def test_delta_publish_brand_scoped_nickname_isolation_and_rollback(tmp_path: Path) -> None:
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        seed_rows = [
            # Velmont series pending ("海雾星云", no space)
            {
                "result": {
                    "recordId": "ser_velmont_1",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "series": _missing_slot("series"),
                        "bag_style": _missing_slot("bag_style"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "series",
                            "rawValue": "海雾星云",
                            "normalizedSurface": "海雾星云",
                            "span": "海雾星云",
                            "source": "structured",
                            "sourceField": "series_name",
                        },
                        {
                            "attrCode": "bag_style",
                            "rawValue": "云朵托特",
                            "normalizedSurface": "云朵托特",
                            "span": "云朵托特",
                            "source": "structured",
                            "sourceField": "style_name",
                        },
                    ],
                    "contentHash": "bs1",
                },
                "fieldTexts": {
                    "brand_name": "Velmont",
                    "series_name": "海雾星云",
                    "style_name": "云朵托特",
                    "title": "Velmont 海雾星云 云朵托特",
                },
            },
            # Velmont series pending with traditional + fullwidth space ("海霧　星雲")
            {
                "result": {
                    "recordId": "ser_velmont_2",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "series": _missing_slot("series"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "series",
                            "rawValue": "海霧　星雲",
                            "normalizedSurface": "海霧　星雲",
                            "span": "海霧　星雲",
                            "source": "structured",
                            "sourceField": "series_name",
                        }
                    ],
                    "contentHash": "bs2",
                },
                "fieldTexts": {"brand_name": "Velmont", "series_name": "海霧　星雲", "title": "Velmont 手提包"},
            },
            # Kestrel with IDENTICAL surface "海雾星云" and "云朵托特" -> MUST NOT be absorbed!
            {
                "result": {
                    "recordId": "ser_kestrel_1",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_kestrel", "Kestrel"),
                        "series": _missing_slot("series"),
                        "bag_style": _missing_slot("bag_style"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "series",
                            "rawValue": "海雾星云",
                            "normalizedSurface": "海雾星云",
                            "span": "海雾星云",
                            "source": "structured",
                            "sourceField": "series_name",
                        },
                        {
                            "attrCode": "bag_style",
                            "rawValue": "云朵托特",
                            "normalizedSurface": "云朵托特",
                            "span": "云朵托特",
                            "source": "structured",
                            "sourceField": "style_name",
                        },
                    ],
                    "contentHash": "bs3",
                },
                "fieldTexts": {
                    "brand_name": "Kestrel",
                    "series_name": "海雾星云",
                    "style_name": "云朵托特",
                    "title": "Kestrel 海雾星云 云朵托特",
                },
            },
        ]
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=seed_rows)

        # Base check: Velmont pending series (hit=2), Kestrel pending series (hit=1), shared pending bag_style (hit=2)
        base_series = store.list_groups(profile_id=pid, attr_code="series")
        assert len(base_series) == 2
        assert {g["scopeKey"]: g["hitCount"] for g in base_series} == {
            "brand:brand_velmont": 2,
            "brand:brand_kestrel": 1,
        }
        base_style = store.list_groups(profile_id=pid, attr_code="bag_style")
        assert len(base_style) == 1 and base_style[0]["status"] == "pending" and base_style[0]["hitCount"] == 2

        cand_doc = _make_release_doc(
            lex,
            release_id="rel_cand_brand_nick_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_velmont_series_nick",
                    "attrCode": "series",
                    "surface": "海雾 星云",
                    "ruleKind": "nickname",
                    "brandScope": "brand_velmont",
                    "targetConceptId": "series_velmont_aurora",
                    "applicableCategories": ["箱包"],
                    "allowedFields": [],
                },
                {
                    "ruleId": "rule_velmont_style_nick",
                    "attrCode": "bag_style",
                    "surface": "云朵 托特",
                    "ruleKind": "nickname",
                    "brandScope": "brand_velmont",
                    "targetConceptId": "bag_style_tote",
                    "applicableCategories": ["箱包"],
                    "allowedFields": [],
                },
            ],
        )

        pub_rep = publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=cand_doc),
            release_snapshot=cand_doc,
            operator="tester",
            reason="publish brand-scoped nicknames",
        )
        assert pub_rep["verificationFailed"] is False
        assert pub_rep["equivalenceCheck"]["equivalent"] is True, pub_rep["equivalenceCheck"]["diffs"]
        assert pub_rep["equivalenceCheck"]["diffCount"] == 0
        # Only the 2 Velmont items changed; Kestrel item untouched!
        assert pub_rep["actuallyChangedItems"] == 2

        after_series = store.list_groups(profile_id=pid, attr_code="series")
        by_scope_series = {g["scopeKey"]: g for g in after_series}
        assert by_scope_series["brand:brand_velmont"]["status"] == "active"
        assert by_scope_series["brand:brand_velmont"]["canonicalName"] == "Aurora"
        assert by_scope_series["brand:brand_velmont"]["hitCount"] == 2
        assert by_scope_series["brand:brand_kestrel"]["status"] == "pending"
        assert by_scope_series["brand:brand_kestrel"]["hitCount"] == 1

        after_style = store.list_groups(profile_id=pid, attr_code="bag_style")
        by_status_style = {g["status"]: g for g in after_style}
        assert by_status_style["active"]["canonicalName"] == "托特包"
        assert by_status_style["active"]["hitCount"] == 1
        assert by_status_style["pending"]["hitCount"] == 1

        # Rollback restores exact base state
        rb_rep = rollback_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, target_release_id=base_rel.release_id),
            target_release_id=base_rel.release_id,
            operator="tester",
            reason="rollback brand-scoped nicknames",
        )
        assert rb_rep["verificationFailed"] is False
        assert rb_rep["equivalenceCheck"]["equivalent"] is True, rb_rep["equivalenceCheck"]["diffs"]
        assert rb_rep["equivalenceCheck"]["diffCount"] == 0
        rb_series = store.list_groups(profile_id=pid, attr_code="series")
        assert all(g["status"] == "pending" for g in rb_series)
        assert {g["scopeKey"]: g["hitCount"] for g in rb_series} == {
            "brand:brand_velmont": 2,
            "brand:brand_kestrel": 1,
        }
        rb_style = store.list_groups(profile_id=pid, attr_code="bag_style")
        assert len(rb_style) == 1 and rb_style[0]["status"] == "pending" and rb_style[0]["hitCount"] == 2
    finally:
        store.close()


# ----------------------------------------------------------------------
# 3. Multi-value attribute: one pending element absorbed, others preserved,
#    dedup element handled, and rollback restores pending equivalence
# ----------------------------------------------------------------------


def test_delta_publish_multivalue_element_absorption_and_rollback(tmp_path: Path) -> None:
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        seed_rows = [
            # M1 matched "日期显示" + 2 OOV atoms ("星轨计时" to be absorbed, "秘境夜光" stays pending)
            {
                "result": {
                    "recordId": "mv_1_mixed",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "腕表",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "functions": {
                            "code": "functions",
                            "status": "ok",
                            "value": ["日期显示"],
                            "values": ["日期显示"],
                            "rawValue": ["日期显示"],
                            "source": "structured",
                            "sourceField": "functions_text",
                            "span": "日期显示",
                            "multiValue": True,
                        },
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "functions",
                            "rawValue": "星轨计时",
                            "normalizedSurface": "星轨计时",
                            "span": "星轨计时",
                            "source": "structured",
                            "sourceField": "functions_text",
                            "isMultiAtom": True,
                        },
                        {
                            "attrCode": "functions",
                            "rawValue": "秘境夜光",
                            "normalizedSurface": "秘境夜光",
                            "span": "秘境夜光",
                            "source": "structured",
                            "sourceField": "functions_text",
                            "isMultiAtom": True,
                        },
                    ],
                    "contentHash": "mv1",
                },
                "fieldTexts": {
                    "brand_name": "Velmont",
                    "functions_text": "日期显示/星轨计时/秘境夜光",
                    "title": "Velmont 腕表",
                },
            },
            # M1 already matched "计时" + OOV "星轨計時" (trad + format variant) -> deduplicates into func_chrono!
            {
                "result": {
                    "recordId": "mv_2_dedup",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "腕表",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "functions": {
                            "code": "functions",
                            "status": "ok",
                            "value": ["计时"],
                            "values": ["计时"],
                            "rawValue": ["计时"],
                            "source": "structured",
                            "sourceField": "functions_text",
                            "span": "计时",
                            "multiValue": True,
                        },
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "functions",
                            "rawValue": "星轨　計時",
                            "normalizedSurface": "星轨　計時",
                            "span": "星轨　計時",
                            "source": "structured",
                            "sourceField": "functions_text",
                            "isMultiAtom": True,
                        }
                    ],
                    "contentHash": "mv2",
                },
                "fieldTexts": {
                    "brand_name": "Velmont",
                    "functions_text": "计时/星轨　計時",
                    "title": "Velmont 计时腕表",
                },
            },
            # M1 missing functions + OOV "星轨计时" only
            {
                "result": {
                    "recordId": "mv_3_oov_only",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "腕表",
                    "attributes": {
                        "brand": _brand_slot("brand_kestrel", "Kestrel"),
                        "functions": _missing_slot("functions"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "functions",
                            "rawValue": "星轨计时",
                            "normalizedSurface": "星轨计时",
                            "span": "星轨计时",
                            "source": "text",
                            "sourceField": "title",
                            "isMultiAtom": True,
                        }
                    ],
                    "contentHash": "mv3",
                },
                "fieldTexts": {"brand_name": "Kestrel", "title": "Kestrel 星轨计时 腕表"},
            },
        ]
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=seed_rows)

        base_funcs = store.list_groups(profile_id=pid, attr_code="functions")
        base_pend = {g["canonicalName"]: g["hitCount"] for g in base_funcs if g["status"] == "pending"}
        assert base_pend.get("星轨计时") == 3
        assert base_pend.get("秘境夜光") == 1

        # Candidate release adds rule "星轨 计时" (with space) -> func_chrono
        cand_doc = _make_release_doc(
            lex,
            release_id="rel_cand_mv_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_func_star_chrono",
                    "attrCode": "functions",
                    "surface": "星轨 计时",
                    "ruleKind": "synonym",
                    "brandScope": "",
                    "targetConceptId": "func_chrono",
                    "applicableCategories": ["腕表"],
                    "allowedFields": [],
                }
            ],
        )

        pub_rep = publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=cand_doc),
            release_snapshot=cand_doc,
            operator="tester",
            reason="absorb multi-value OOV atom",
        )
        assert pub_rep["verificationFailed"] is False
        assert pub_rep["equivalenceCheck"]["equivalent"] is True, pub_rep["equivalenceCheck"]["diffs"]
        assert pub_rep["equivalenceCheck"]["diffCount"] == 0
        assert pub_rep["actuallyChangedItems"] == 3

        after_funcs = store.list_groups(profile_id=pid, attr_code="functions")
        after_active = {g["canonicalName"]: g["hitCount"] for g in after_funcs if g["status"] == "active"}
        after_pend = {g["canonicalName"]: g["hitCount"] for g in after_funcs if g["status"] == "pending"}
        assert after_active == {"日期显示": 1, "计时": 3}
        assert after_pend == {"秘境夜光": 1}

        # Rollback restores ALL 3 items (including deduplicated mv_2_dedup!) back to pending
        rb_rep = rollback_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, target_release_id=base_rel.release_id),
            target_release_id=base_rel.release_id,
            operator="tester",
            reason="rollback multi-value absorption",
        )
        assert rb_rep["verificationFailed"] is False
        assert rb_rep["equivalenceCheck"]["equivalent"] is True, rb_rep["equivalenceCheck"]["diffs"]
        assert rb_rep["equivalenceCheck"]["diffCount"] == 0
        rb_funcs = store.list_groups(profile_id=pid, attr_code="functions")
        rb_active = {g["canonicalName"]: g["hitCount"] for g in rb_funcs if g["status"] == "active"}
        rb_pend = {g["canonicalName"]: g["hitCount"] for g in rb_funcs if g["status"] == "pending"}
        assert rb_active == {"日期显示": 1, "计时": 1}
        assert rb_pend == {"星轨计时": 3, "秘境夜光": 1}
    finally:
        store.close()


# ----------------------------------------------------------------------
# 4. `--verify-equivalence` failure: non-zero exit for BOTH publish and
#    rollback, report marks verificationFailed + diffs, §6.3 lock preserved
# ----------------------------------------------------------------------


def test_verify_equivalence_failure_exits_nonzero_for_publish_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        seed_rows = [
            {
                "result": {
                    "recordId": "vf_1",
                    "sourceDataset": "ds_fictional",
                    "status": "ok",
                    "category": "箱包",
                    "attributes": {
                        "brand": _brand_slot("brand_velmont", "Velmont"),
                        "material": _missing_slot("material"),
                    },
                    "groups": {},
                    "oovEvidences": [
                        {
                            "attrCode": "material",
                            "rawValue": "Velmont纹理面料",
                            "normalizedSurface": "velmont纹理面料",
                            "span": "Velmont纹理面料",
                            "source": "structured",
                            "sourceField": "material_name",
                        }
                    ],
                    "contentHash": "vf1",
                },
                "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": "Velmont 手提包"},
            }
        ]
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=seed_rows)

        cand_doc = _make_release_doc(
            lex,
            release_id="rel_cand_vf_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_vf_mat",
                    "attrCode": "material",
                    "surface": "Velmont 纹理面料",
                    "ruleKind": "synonym",
                    "brandScope": "",
                    "targetConceptId": "mat_fabric",
                    "applicableCategories": [],
                    "allowedFields": [],
                }
            ],
        )
        cand_path = tmp_path / "cand_vf.json"
        cand_path.write_text(json.dumps(cand_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        fake_fail_eq = {
            "equivalent": False,
            "itemWatermarkCount": 1,
            "incrementalGroupCount": 2,
            "fullRebuildGroupCount": 1,
            "diffCount": 3,
            "diffs": [
                "groups_only_in_incremental:[('material', '', 'fake_pending_gc')]",
                "member_diff:('material', '', 'fake_pending_gc'):inc=1 vs full=0",
                "totals_diff:inc={('material', 'pending'): 1} vs full={}",
            ],
            "a10Incremental": {"status": "pass", "drift_groups": 0},
            "a10FullRebuild": {"status": "pass", "drift_groups": 0},
        }

        # --- Part A: publish --verify-equivalence fails -> exit code != 0, report marks verificationFailed ---
        monkeypatch.setattr(
            review_release,
            "verify_release_equivalence_against_full_rebuild",
            lambda *a, **kw: dict(fake_fail_eq),
        )
        pub_fail_rep_path = tmp_path / "pub_fail_report.json"
        rc_pub_fail = v4_review_cli.main(
            [
                "publish",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-json",
                str(cand_path),
                "--operator",
                "tester",
                "--reason",
                "simulate equivalence drift on publish",
                "--out-report",
                str(pub_fail_rep_path),
            ]
        )
        assert rc_pub_fail != 0
        pub_fail_rep = json.loads(pub_fail_rep_path.read_text(encoding="utf-8"))
        assert pub_fail_rep["verificationFailed"] is True
        assert pub_fail_rep["status"] == "failed"
        assert pub_fail_rep["autoRolledBack"] is False
        assert pub_fail_rep["equivalenceCheck"]["equivalent"] is False
        assert pub_fail_rep["equivalenceCheck"]["diffCount"] == 3
        assert pub_fail_rep["equivalenceCheck"]["diffs"] == fake_fail_eq["diffs"]

        # Per M2 §6.3: active_release_id is NOT flipped, maintenance_job_id stays locked, job status is 'failed'
        mstate = store.get_profile_maintenance_state(pid)
        assert mstate["activeReleaseId"] == base_rel.release_id
        assert mstate["maintenanceJobId"] == pub_fail_rep["jobId"]
        with pytest.raises(ProfileMaintenanceError):
            store.list_groups_page_json(profile_id=pid, limit=10, offset=0)

        # Operator can recover cleanly by re-running publish (with real verifier restored) per §6.3!
        monkeypatch.setattr(
            review_release,
            "verify_release_equivalence_against_full_rebuild",
            verify_release_equivalence_against_full_rebuild,
        )
        pub_ok_rep_path = tmp_path / "pub_ok_report.json"
        rc_pub_ok = v4_review_cli.main(
            [
                "publish",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-json",
                str(cand_path),
                "--operator",
                "tester",
                "--reason",
                "resume publish after verification failure",
                "--out-report",
                str(pub_ok_rep_path),
            ]
        )
        assert rc_pub_ok == 0
        pub_ok_rep = json.loads(pub_ok_rep_path.read_text(encoding="utf-8"))
        assert pub_ok_rep["verificationFailed"] is False
        assert pub_ok_rep["resumedFromJobId"] == pub_fail_rep["jobId"]
        assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == "rel_cand_vf_v1"
        assert store.get_profile_maintenance_state(pid)["maintenanceJobId"] is None

        # --- Part B: rollback --verify-equivalence fails -> exit code != 0, report marks verificationFailed ---
        monkeypatch.setattr(
            review_release,
            "verify_release_equivalence_against_full_rebuild",
            lambda *a, **kw: dict(fake_fail_eq),
        )
        rb_fail_rep_path = tmp_path / "rb_fail_report.json"
        rc_rb_fail = v4_review_cli.main(
            [
                "rollback",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-id",
                base_rel.release_id,
                "--operator",
                "tester",
                "--reason",
                "simulate equivalence drift on rollback",
                "--out-report",
                str(rb_fail_rep_path),
            ]
        )
        assert rc_rb_fail != 0
        rb_fail_rep = json.loads(rb_fail_rep_path.read_text(encoding="utf-8"))
        assert rb_fail_rep["verificationFailed"] is True
        assert rb_fail_rep["status"] == "failed"
        assert rb_fail_rep["autoRolledBack"] is False
        assert rb_fail_rep["equivalenceCheck"]["equivalent"] is False
        assert rb_fail_rep["equivalenceCheck"]["diffCount"] == 3
        assert rb_fail_rep["equivalenceCheck"]["diffs"] == fake_fail_eq["diffs"]

        # Per M2 §6.3: active_release_id stays on cand release, maintenance_job_id stays locked
        mstate_rb = store.get_profile_maintenance_state(pid)
        assert mstate_rb["activeReleaseId"] == "rel_cand_vf_v1"
        assert mstate_rb["maintenanceJobId"] == rb_fail_rep["jobId"]

        # Real verifier rollback takes over failed maintenance job and completes cleanly
        monkeypatch.setattr(
            review_release,
            "verify_release_equivalence_against_full_rebuild",
            verify_release_equivalence_against_full_rebuild,
        )
        rb_ok_rep_path = tmp_path / "rb_ok_report.json"
        rc_rb_ok = v4_review_cli.main(
            [
                "rollback",
                "--store-dir",
                str(tmp_path / "store"),
                "--profile-id",
                pid,
                "--release-id",
                base_rel.release_id,
                "--operator",
                "tester",
                "--reason",
                "complete rollback cleanly",
                "--out-report",
                str(rb_ok_rep_path),
            ]
        )
        assert rc_rb_ok == 0
        rb_ok_rep = json.loads(rb_ok_rep_path.read_text(encoding="utf-8"))
        assert rb_ok_rep["verificationFailed"] is False
        assert rb_ok_rep["equivalenceCheck"]["equivalent"] is True
        assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == base_rel.release_id
        assert store.get_profile_maintenance_state(pid)["maintenanceJobId"] is None

        # Python API also raises ReviewEquivalenceError with report attached when verify_equivalence fails
        monkeypatch.setattr(review_release, "verify_release_equivalence_against_full_rebuild", lambda *a, **kw: dict(fake_fail_eq))
        with pytest.raises(ReviewEquivalenceError) as exc_info:
            publish_review_release(
                store,
                profile_id=pid,
                **_preview_args(store, pid, release_snapshot=cand_doc),
                release_snapshot=cand_doc,
                operator="tester",
                reason="direct api equivalence failure check",
            )
        assert exc_info.value.report["verificationFailed"] is True
        assert exc_info.value.report["equivalenceCheck"]["diffs"] == fake_fail_eq["diffs"]
        assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == base_rel.release_id
    finally:
        store.close()


def test_delta_publish_pure_narrowing_suppression_and_multichunk_pending_repoint(tmp_path: Path) -> None:
    """Covers (a) 0 matching + 1 narrowed-out pending item (exact diffCount=3 drill pattern)
    and (b) >32 items sharing a pending alias split across matching & narrowed-out chunks."""
    store, pid, compiled, lex, base_rel = _setup_store_and_base(tmp_path)
    try:
        # Part A: Single pending item in 腕表 while new rule narrows to 箱包 (0 items enter mat_fabric)
        _seed_items(
            store,
            profile_id=pid,
            compiled=compiled,
            m2_release=base_rel,
            items=[
                {
                    "result": {
                        "recordId": "only_watch_pending",
                        "sourceDataset": "ds_fictional",
                        "status": "ok",
                        "category": "腕表",
                        "attributes": {
                            "brand": _brand_slot("brand_velmont", "Velmont"),
                            "material": _missing_slot("material"),
                        },
                        "groups": {},
                        "oovEvidences": [
                            {
                                "attrCode": "material",
                                "rawValue": "Velmont纹理面料",
                                "normalizedSurface": "velmont纹理面料",
                                "span": "Velmont纹理面料",
                                "source": "structured",
                                "sourceField": "material_name",
                            }
                        ],
                        "contentHash": "owp1",
                    },
                    "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": "Velmont 腕表"},
                }
            ],
        )
        cand_narrow = _make_release_doc(
            lex,
            release_id="rel_narrow_zero_match_v1",
            parent_release_id=base_rel.release_id,
            approved_rules=[
                {
                    "ruleId": "rule_narrow_bag_only",
                    "attrCode": "material",
                    "surface": "Velmont 纹理面料",
                    "ruleKind": "synonym",
                    "brandScope": "",
                    "targetConceptId": "mat_fabric",
                    "applicableCategories": ["箱包"],
                    "allowedFields": ["material_name"],
                }
            ],
        )
        pub_a = publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=cand_narrow),
            release_snapshot=cand_narrow,
            operator="tester",
            reason="pure narrowing suppression parity",
        )
        assert pub_a["verificationFailed"] is False
        assert pub_a["equivalenceCheck"]["equivalent"] is True, pub_a["equivalenceCheck"]["diffs"]
        assert pub_a["actuallyChangedItems"] == 1
        assert store.list_groups(profile_id=pid, attr_code="material") == []

        rb_a = rollback_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, target_release_id=base_rel.release_id),
            target_release_id=base_rel.release_id,
            operator="tester",
            reason="restore pure suppressed pending",
        )
        assert rb_a["verificationFailed"] is False
        assert rb_a["equivalenceCheck"]["equivalent"] is True, rb_a["equivalenceCheck"]["diffs"]
        assert len(store.list_groups(profile_id=pid, attr_code="material")) == 1

        # Part B: Add 39 more items sharing the same pending alias (total 40 > 32 chunk size:
        # 35 箱包 matching + 5 腕表 narrowed-out) and verify multi-chunk publish + rollback!
        extra_items: list[dict[str, Any]] = []
        for idx in range(35):
            extra_items.append(
                {
                    "result": {
                        "recordId": f"mc_bag_{idx:02d}",
                        "sourceDataset": "ds_fictional",
                        "status": "ok",
                        "category": "箱包",
                        "attributes": {
                            "brand": _brand_slot("brand_velmont", "Velmont"),
                            "material": _missing_slot("material"),
                        },
                        "groups": {},
                        "oovEvidences": [
                            {
                                "attrCode": "material",
                                "rawValue": "Velmont纹理面料",
                                "normalizedSurface": "velmont纹理面料",
                                "span": "Velmont纹理面料",
                                "source": "structured",
                                "sourceField": "material_name",
                            }
                        ],
                        "contentHash": f"mcb{idx}",
                    },
                    "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": f"Velmont 包 {idx}"},
                }
            )
        for idx in range(4):
            extra_items.append(
                {
                    "result": {
                        "recordId": f"mc_watch_{idx:02d}",
                        "sourceDataset": "ds_fictional",
                        "status": "ok",
                        "category": "腕表",
                        "attributes": {
                            "brand": _brand_slot("brand_velmont", "Velmont"),
                            "material": _missing_slot("material"),
                        },
                        "groups": {},
                        "oovEvidences": [
                            {
                                "attrCode": "material",
                                "rawValue": "Velmont纹理面料",
                                "normalizedSurface": "velmont纹理面料",
                                "span": "Velmont纹理面料",
                                "source": "structured",
                                "sourceField": "material_name",
                            }
                        ],
                        "contentHash": f"mcw{idx}",
                    },
                    "fieldTexts": {"brand_name": "Velmont", "material_name": "Velmont纹理面料", "title": f"Velmont 表 {idx}"},
                }
            )
        _seed_items(store, profile_id=pid, compiled=compiled, m2_release=base_rel, items=extra_items)
        assert store.list_groups(profile_id=pid, attr_code="material")[0]["hitCount"] == 40

        cand_mc = _make_release_doc(
            lex,
            release_id="rel_narrow_multichunk_v2",
            parent_release_id=base_rel.release_id,
            approved_rules=cand_narrow["approvedRules"],
        )
        pub_b = publish_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, release_snapshot=cand_mc),
            release_snapshot=cand_mc,
            operator="tester",
            reason="multi-chunk 40-item pending repoint + narrowing suppression",
            max_chunk_size=32,
        )
        assert pub_b["chunksProcessed"] == 2
        assert pub_b["verificationFailed"] is False
        assert pub_b["equivalenceCheck"]["equivalent"] is True, pub_b["equivalenceCheck"]["diffs"]
        mat_b = store.list_groups(profile_id=pid, attr_code="material")
        assert len(mat_b) == 1 and mat_b[0]["canonicalName"] == "织物" and mat_b[0]["hitCount"] == 35

        rb_b = rollback_review_release(
            store,
            profile_id=pid,
            **_preview_args(store, pid, target_release_id=base_rel.release_id),
            target_release_id=base_rel.release_id,
            operator="tester",
            reason="multi-chunk rollback restores all 40 pending items",
            max_chunk_size=32,
        )
        assert rb_b["verificationFailed"] is False
        assert rb_b["equivalenceCheck"]["equivalent"] is True, rb_b["equivalenceCheck"]["diffs"]
        mat_rb_b = store.list_groups(profile_id=pid, attr_code="material")
        assert len(mat_rb_b) == 1 and mat_rb_b[0]["status"] == "pending" and mat_rb_b[0]["hitCount"] == 40
    finally:
        store.close()

