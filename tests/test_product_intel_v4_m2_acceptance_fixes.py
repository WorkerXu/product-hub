"""Targeted acceptance-blocker regression tests & fictional 3.0.8 vs 3.0.9 differential proof.

Covers all 4 M2 acceptance blockers using strictly fictional products/brands/series:
1. Blocker 1 (S5): attr-bucket jump + bidirectional reverse pagination + adaptive covering
   substring search `q` (no inverted index) parity with ground-truth SQL, pooled RO connections,
   and 200 ms `q` budget in `v4_scale_bench.py`.
2. Blocker 2 (R6.5): R6.3 protections enforced before R6.5; repeated-brand and all active
   non-retired official series (including synonyms) are never killed by R6.5.
3. Blocker 3 (Series rescan): no unguarded field substring scan outside R6.5; M1 parity on
   placeholders, category words, brand-only, empty series; boundary & color/material prefix guards.
4. Blocker 4 (WAL checkpoints): periodic PASSIVE checkpoints never fall inside chunk commit or
   grouping+ledger CPU/wall timers and can be explicitly deferred between chunks.
5. Mandatory Fictional Product Differential Test: 3.0.8 vs 3.0.9 across all required shapes;
   only items hitting R6.5 lexicon entries may change.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

import pytest

from product_intel.model_client import ModelClient
from product_intel.offline_eval import MockModelTransport
from product_intel.schemas import DEFAULT_MODEL_SETTINGS
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import _extract_single_v4_m1, finalize_and_persist_v4_chunk
from product_intel.v4_grouping import apply_v4_m2_grouping
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_lexicon import load_v4_public_lexicon
from product_intel.v4_m2_release import (
    build_base_m2_release_from_lexicon,
    compile_m2_release,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    compile_v4_bundle,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from product_intel.v4_scale_bench import (
    measure_s5_pagination_fastapi,
    seed_v4_scale_groups_db,
)
from tools.attr_eval.adapter_product_intel import export_ledger_snapshot_from_sqlite
from tools.attr_eval.score import score_a10


# ------------------------------------------------------------------------------
# Fictional 3.0.8 & 3.0.9 Lexicon Builders (Zero real brand/product names)
# ------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _syn_entries(canonical: str, synonyms: list[str]) -> list[dict[str, Any]]:
    out = [{"surface": canonical, "normalized_key": canonical.lower().strip(), "is_canonical": True}]
    for s in synonyms:
        out.append({"surface": s, "normalized_key": s.lower().strip(), "is_canonical": False})
    return out


def _write_fictional_lexicon_bundle(
    dest_dir: Path,
    *,
    version: str,
    include_r65: bool,
) -> Path:
    """Create a strictly fictional v3 lexicon directory for 3.0.8 vs 3.0.9 differential tests."""
    dest_dir.mkdir(parents=True, exist_ok=True)

    aurora_syns = ["极光", "Aurora"]
    if not include_r65:
        # In 3.0.8, pattern word "波点花纹" was still attached as a synonym (removed in 3.0.9)
        aurora_syns.append("波点花纹")

    concepts: list[dict[str, Any]] = [
        # Categories
        {
            "concept_id": "cat_bag",
            "canonical_name": "箱包",
            "synonyms": ["手提包", "手袋", "包包"],
            "synonym_entries": _syn_entries("箱包", ["手提包", "手袋", "包包"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["箱包"],
        },
        {
            "concept_id": "cat_apparel",
            "canonical_name": "服装",
            "synonyms": ["连衣裙", "针织开衫", "开衫"],
            "synonym_entries": _syn_entries("服装", ["连衣裙", "针织开衫", "开衫"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["服装"],
        },
        {
            "concept_id": "cat_accessory",
            "canonical_name": "配饰",
            "synonyms": ["墨镜", "太阳镜"],
            "synonym_entries": _syn_entries("配饰", ["墨镜", "太阳镜"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["配饰"],
        },
        {
            "concept_id": "cat_watch",
            "canonical_name": "腕表",
            "synonyms": ["手表"],
            "synonym_entries": _syn_entries("腕表", ["手表"]),
            "applicable_attrs": ["category"],
            "applicable_categories": ["腕表"],
        },
        # Fictional Brands
        {
            "concept_id": "brand_velmont",
            "canonical_name": "Velmont",
            "synonyms": ["维蒙特", "VELMONT"],
            "synonym_entries": _syn_entries("Velmont", ["维蒙特", "VELMONT"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "服装", "配饰", "腕表"],
        },
        {
            "concept_id": "brand_kestrel",
            "canonical_name": "Kestrel",
            "synonyms": ["凯斯特", "KESTREL"],
            "synonym_entries": _syn_entries("Kestrel", ["凯斯特", "KESTREL"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "服装", "配饰", "腕表"],
        },
        {
            "concept_id": "brand_solara",
            "canonical_name": "Solara",
            "synonyms": ["索拉拉", "SOLARA"],
            "synonym_entries": _syn_entries("Solara", ["索拉拉", "SOLARA"]),
            "applicable_attrs": ["brand"],
            "applicable_categories": ["箱包", "服装", "配饰", "腕表"],
        },
        # Official Repeated-Brand Series (must survive R6.3 + R6.5!)
        {
            "concept_id": "series_velmont_velmont",
            "canonical_name": "Velmont Velmont",
            "synonyms": ["VELMONT VELMONT"],
            "synonym_entries": _syn_entries("Velmont Velmont", ["VELMONT VELMONT"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_kestrel",
            "canonical_name": "Kestrel Kestrel",
            "synonyms": ["KESTREL KESTREL"],
            "synonym_entries": _syn_entries("Kestrel Kestrel", ["KESTREL KESTREL"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "配饰"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_solara_solara",
            "canonical_name": "Solara Solara",
            "synonyms": ["SOLARA SOLARA"],
            "synonym_entries": _syn_entries("Solara Solara", ["SOLARA SOLARA"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "服装"],
            "brand_scope": ["brand_solara"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Single-letter official series ("V" for Velmont, "Kestrel K" for Kestrel)
        {
            "concept_id": "series_velmont_v",
            "canonical_name": "V",
            "synonyms": [],
            "synonym_entries": _syn_entries("V", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "服装"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_k",
            "canonical_name": "Kestrel K",
            "synonyms": ["K"],
            "synonym_entries": _syn_entries("Kestrel K", ["K"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "配饰"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Digit & connector & generic official series (R6.3 protections)
        {
            "concept_id": "series_velmont_8",
            "canonical_name": "Velmont 8",
            "synonyms": [],
            "synonym_entries": _syn_entries("Velmont 8", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_solara_de_paris",
            "canonical_name": "Solara de Paris",
            "synonyms": [],
            "synonym_entries": _syn_entries("Solara de Paris", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_solara"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_velmont_classic",
            "canonical_name": "Velmont Classic",
            "synonyms": [],
            "synonym_entries": _syn_entries("Velmont Classic", []),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Standard official series (incl. color-prefix homonym "琥珀" for Solara)
        {
            "concept_id": "series_velmont_aurora",
            "canonical_name": "Aurora",
            "synonyms": aurora_syns,
            "synonym_entries": _syn_entries("Aurora", aurora_syns),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "服装", "配饰", "腕表"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_kestrel_horizon",
            "canonical_name": "Horizon",
            "synonyms": ["地平线", "Kestrel Horizon"],
            "synonym_entries": _syn_entries("Horizon", ["地平线", "Kestrel Horizon"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包", "腕表"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_solara_amber",
            "canonical_name": "琥珀",
            "synonyms": ["Amber"],
            "synonym_entries": _syn_entries("琥珀", ["Amber"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["配饰", "箱包"],
            "brand_scope": ["brand_solara"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        {
            "concept_id": "series_velmont_basket",
            "canonical_name": "Velmont Basket",
            "synonyms": ["Basket"],
            "synonym_entries": _syn_entries("Velmont Basket", ["Basket"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_velmont"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Active series whose synonym contains a pattern token (category-scoped to 箱包)
        {
            "concept_id": "series_kestrel_scale_tote",
            "canonical_name": "Scale Tote",
            "synonyms": ["鱼鳞纹托特包"],
            "synonym_entries": _syn_entries("Scale Tote", ["鱼鳞纹托特包"]),
            "applicable_attrs": ["series"],
            "applicable_categories": ["箱包"],
            "brand_scope": ["brand_kestrel"],
            "requires_brand_scope": True,
            "export_global_key": False,
        },
        # Colors & materials
        {
            "concept_id": "color_amber_brown",
            "canonical_name": "琥珀棕",
            "synonyms": ["琥珀棕色", "焦糖琥珀棕"],
            "synonym_entries": _syn_entries("琥珀棕", ["琥珀棕色", "焦糖琥珀棕"]),
            "applicable_attrs": ["color"],
            "applicable_categories": ["配饰", "箱包", "服装"],
        },
        {
            "concept_id": "color_black",
            "canonical_name": "黑色",
            "synonyms": ["黑"],
            "synonym_entries": _syn_entries("黑色", ["黑"]),
            "applicable_attrs": ["color"],
            "applicable_categories": ["箱包", "服装", "配饰", "腕表"],
        },
        {
            "concept_id": "mat_acetate",
            "canonical_name": "板材",
            "synonyms": ["醋酸板材"],
            "synonym_entries": _syn_entries("板材", ["醋酸板材"]),
            "applicable_attrs": ["material"],
            "applicable_categories": ["配饰"],
        },
        {
            "concept_id": "mat_calfskin",
            "canonical_name": "牛皮",
            "synonyms": ["小牛皮"],
            "synonym_entries": _syn_entries("牛皮", ["小牛皮"]),
            "applicable_attrs": ["material"],
            "applicable_categories": ["箱包"],
        },
        {
            "concept_id": "metal_steel",
            "canonical_name": "精钢",
            "synonyms": ["不锈钢"],
            "synonym_entries": _syn_entries("精钢", ["不锈钢"]),
            "applicable_attrs": ["case_material", "metal"],
            "applicable_categories": ["腕表", "配饰"],
        },
    ]

    if not include_r65:
        # In 3.0.8, "双V" and "鱼鳞纹" were still active concepts (retired in 3.0.9)
        concepts.append(
            {
                "concept_id": "series_velmont_vv_retired",
                "canonical_name": "双V",
                "synonyms": ["VV", "经典双V"],
                "synonym_entries": _syn_entries("双V", ["VV", "经典双V"]),
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "服装", "配饰"],
                "brand_scope": ["brand_velmont"],
                "requires_brand_scope": True,
                "export_global_key": False,
            }
        )
        concepts.append(
            {
                "concept_id": "series_kestrel_fishscale_retired",
                "canonical_name": "鱼鳞纹",
                "synonyms": ["鱼鳞花纹"],
                "synonym_entries": _syn_entries("鱼鳞纹", ["鱼鳞花纹"]),
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "配饰"],
                "brand_scope": ["brand_kestrel"],
                "requires_brand_scope": True,
                "export_global_key": False,
            }
        )

    retired_concepts = (
        [
            {
                "concept_id": "series_velmont_vv_retired",
                "canonical_name": "双V",
                "synonyms": ["VV", "经典双V"],
                "synonym_entries": _syn_entries("双V", ["VV", "经典双V"]),
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "服装", "配饰"],
                "brand_scope": ["brand_velmont"],
                "requires_brand_scope": True,
                "export_global_key": False,
            },
            {
                "concept_id": "series_kestrel_fishscale_retired",
                "canonical_name": "鱼鳞纹",
                "synonyms": ["鱼鳞花纹"],
                "synonym_entries": _syn_entries("鱼鳞纹", ["鱼鳞花纹"]),
                "applicable_attrs": ["series"],
                "applicable_categories": ["箱包", "配饰"],
                "brand_scope": ["brand_kestrel"],
                "requires_brand_scope": True,
                "export_global_key": False,
            },
        ]
        if include_r65
        else []
    )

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

    open_doc: dict[str, Any] = {
        "version": version,
        "open_attributes": {
            "model_code": {
                "eval_bucket": "A2/A3",
                "categories": ["箱包", "服装", "配饰", "腕表"],
                "evidence_policy": "text_or_structured_only",
                "rule_refs": ["R9.1"],
                "validation_regex": r"^(?=.*[a-z1-9])(?:[a-z0-9][a-z0-9 ./\-_]*[a-z0-9]|[a-z0-9]{2,})$",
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
                        "all": ["brand", "series", "color", "material", "model_code"],
                        "image_allowed": ["color", "material"],
                    },
                    "服装": {
                        "all": ["brand", "series", "color", "model_code"],
                        "image_allowed": ["color"],
                    },
                    "配饰": {
                        "all": ["brand", "series", "color", "material", "metal", "model_code"],
                        "image_allowed": ["color", "material"],
                    },
                    "腕表": {
                        "all": ["brand", "series", "color", "case_material", "model_code"],
                        "image_allowed": ["color"],
                    },
                }
            },
        },
        {
            "rule_id": "R3.2",
            "title": "Placeholder values",
            "params": {
                "placeholders": ["暂无", "无", "其他", "其它", "通用", "经典款", "基础款", "-", "--", "n/a", "无系列", "不限"],
            },
        },
        {
            "rule_id": "R6.1",
            "title": "Category words are not series",
            "params": {
                "category_words": ["墨镜", "太阳镜", "手提包", "手袋", "腕表", "手表", "连衣裙", "运动鞋", "针织开衫"],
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
                        {"surface": "星芒标志", "brand_scope": "brand_velmont"},
                        {"surface": "星芒logo", "brand_scope": "brand_velmont"},
                        {"surface": "双K", "brand_scope": "brand_kestrel"},
                        {"surface": "Logo", "brand_scope": None},
                        {"surface": "标志", "brand_scope": None},
                        {"surface": "金属标志", "brand_scope": None},
                    ],
                    "pattern_words": ["鱼鳞纹", "鱼鳞花纹", "波点花纹", "波点纹", "老花纹"],
                    "descriptor_words": ["经典", "新款", "迷你", "系列", "金属", "装饰", "款", "纯", "标志", "标识"],
                },
            }
        )

    norm_rules: dict[str, Any] = {
        "version": version,
        "normalization_algorithm": {
            "rule_id": "R9.1",
            "punct_map": {"×": "*", "＊": "*", "（": "(", "）": ")"},
            "trad_to_simp_map": {"雙": "双", "紋": "纹", "經": "经", "飾": "饰", "錶": "表"},
            "tm_sentinel": "U+E000",
            "test_vectors": [
                {"a": "  Velmont  Aurora  ", "b": "velmont aurora", "expected_equal": True},
                {"a": "雙V", "b": "双v", "expected_equal": True},
            ],
        },
        "rules": rules_list,
    }
    equiv_doc = {"version": version, "groups": []}

    (dest_dir / "concepts.json").write_text(json.dumps(concepts_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (dest_dir / "normalization_and_rules.json").write_text(json.dumps(norm_rules, ensure_ascii=False, indent=2), encoding="utf-8")
    (dest_dir / "equivalence.json").write_text(json.dumps(equiv_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    (dest_dir / "open_value_rules.json").write_text(json.dumps(open_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "version": version,
        "id_mappings": {},
        "files": {
            fn: {"sha256": _sha256_file(dest_dir / fn)}
            for fn in ("concepts.json", "normalization_and_rules.json", "equivalence.json", "open_value_rules.json")
        },
    }
    (dest_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest_dir


def _build_fictional_compiled_and_release(
    lex_dir: Path,
    *,
    release_id: str,
    approved_rules: list[dict[str, Any]] | None = None,
) -> tuple[Any, Any]:
    bundle = deepcopy(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR))
    bundle["globalConfig"]["publicLexiconPath"] = str(lex_dir)
    keep_cats = {"箱包", "服装", "配饰", "腕表"}
    allowed_attrs_by_cat = {
        "箱包": {"brand", "series", "color", "material", "model_code"},
        "服装": {"brand", "series", "color", "model_code"},
        "配饰": {"brand", "series", "color", "material", "metal", "model_code"},
        "腕表": {"brand", "series", "color", "case_material", "model_code"},
    }
    for ra in bundle.get("rootAttributes") or []:
        ra["imagePolicy"] = "never"
        ra.pop("imageConfig", None)
        rc = (ra.get("parseConfig") or {}).get("routeConfig")
        if isinstance(rc, dict):
            rc["targetCategories"] = ["箱包", "服装", "配饰", "腕表"]
        if str(ra.get("code")) == "series":
            fb = (ra.setdefault("parseConfig", {})).get("fallbackScan")
            if isinstance(fb, dict):
                fb["minAsciiSeriesScanLen"] = 2
            ra["parseConfig"]["detectSeriesConflictWithText"] = True
    new_branches = []
    for br in bundle.get("branches") or []:
        cname = str(br.get("routeCanonicalName") or br.get("name") or "")
        if not br.get("terminal") and cname not in keep_cats:
            continue
        br = deepcopy(br)
        if not br.get("terminal"):
            allowed = allowed_attrs_by_cat[cname]
            br["attributes"] = [a for a in (br.get("attributes") or []) if str(a.get("code")) in allowed]
            for a in br["attributes"]:
                a["imagePolicy"] = "never"
                a.pop("imageConfig", None)
                if str(a.get("code")) == "series":
                    fb = (a.setdefault("parseConfig", {})).get("fallbackScan")
                    if isinstance(fb, dict):
                        fb["minAsciiSeriesScanLen"] = 2
                    a["parseConfig"]["detectSeriesConflictWithText"] = True
        new_branches.append(br)
    bundle["branches"] = new_branches
    bundle["bindings"] = [
        {
            "datasetName": "fictional",
            "sourceType": "json_records",
            "fieldContracts": {
                "descriptiveTextFields": ["title", "name"],
                "labeledTextFields": [],
                "seriesFields": ["series_name"],
                "structuredFields": ["category_name", "brand_name", "series_name", "color", "material", "metal", "case_material"],
            },
            "allowedFields": [
                "category_name",
                "brand_name",
                "series_name",
                "color",
                "material",
                "metal",
                "case_material",
                "title",
                "name",
            ],
        }
    ]
    compiled = compile_v4_bundle(bundle, lexicon_dir=lex_dir)
    assert compiled.lexicon is not None
    if approved_rules:
        eq_sha = compiled.lexicon.file_sha256s.get("equivalence.json") or _sha256_file(lex_dir / "equivalence.json")
        doc = {
            "releaseId": release_id,
            "lexiconDir": str(lex_dir),
            "lexiconVersion": compiled.lexicon.version,
            "lexiconManifestSha256": compiled.lexicon.manifest_sha256,
            "equivalenceTableSha256": eq_sha,
            "approvedRules": approved_rules,
            "declaredGroups": [],
        }
        rel = compile_m2_release(doc, profile=compiled)
    else:
        rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id=release_id)
    return compiled, rel


# ------------------------------------------------------------------------------
# Blocker 1 Tests: S5 Reverse/Bucket Pagination, Adaptive Substring `q`, Budget
# ------------------------------------------------------------------------------


def test_blocker1_s5_pagination_and_q_search_exact_parity_and_200ms_budget(tmp_path: Path) -> None:
    store = ProductIntelStore(tmp_path / "s5_parity_store")
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    profile, _ = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    pid = profile["id"]

    # Seed > 4,000 groups to exercise BOTH attr-bucket jump + bidirectional reverse scan
    # AND Branch B covering/partial search paths (not just small-base Branch A).
    seed_info = seed_v4_scale_groups_db(
        store,
        profile_id=pid,
        target_groups=4600,
        seed=20261214,
        hot_alias_count=15,
        hot_obs_count=60,
    )
    assert seed_info["groupsAfter"] == 4600

    # Insert tricky edge-case groups via store API (so pi_v4_group_totals stays 100% synced!):
    # 1. Non-hex custom group_code
    g_nonhex = store.create_group(
        profile_id=pid,
        attr_code="series",
        canonical_name="NonHex Custom Canonical",
        group_code="CUSTOM_NONHEX_ZZ99",
        status="active",
        aliases=["NonHex Custom Canonical", "NONHEX  SPACED  ALIAS"],
    )
    # 2. Alias whose normalized_alias != lower(raw_alias) (extra spaces / fullwidth)
    g_normdiff = store.create_group(
        profile_id=pid,
        attr_code="bag_style",
        canonical_name="Spaced Style",
        group_code="STYLE_NORM_DIFF_01",
        status="active",
        aliases=["Spaced Style", "ＡＢＣ   UniqueNormTok"],
    )
    # 3. Brand-scoped alias targeting a shared parentless group (scope_key="")
    g_shared = store.create_group(
        profile_id=pid,
        attr_code="bag_style",
        scope_key="",
        canonical_name="Shared Fictional Tote",
        group_code="SHARED_TOTE_CODE_77",
        status="active",
        aliases=["Shared Fictional Tote"],
    )
    with store._lock, closing(store._connect()) as wconn, wconn:
        wconn.execute(
            """
            INSERT INTO pi_attr_aliases (
                id, profile_id, attr_code, scope_key, group_id,
                raw_alias, normalized_alias, source, hit_count, created_at
            ) VALUES ('als_scoped_to_shared', ?, 'bag_style', 'brand:brand_velmont', ?,
                      'VELMONT_SCOPED_NICK_88', 'velmont_scoped_nick_88', 'nickname', 2, '2026-12-14')
            """,
            (pid, g_shared["id"]),
        )
    # Force normalized_alias difference explicitly to guarantee norm_diff index membership
    with store._lock, closing(store._connect()) as wconn, wconn:
        wconn.execute(
            "UPDATE pi_attr_aliases SET raw_alias = 'Alpha  Beta   Gamma', normalized_alias = 'alpha beta gamma' "
            "WHERE group_id = ? AND raw_alias LIKE '%UniqueNormTok%'",
            (g_normdiff["id"],),
        )

    def _naive_sql(
        *,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[str]]:
        clauses = ["g.profile_id = ?"]
        params: list[Any] = [pid]
        if attr_code:
            clauses.append("g.attr_code = ?")
            params.append(attr_code)
        if scope_key is not None:
            clauses.append("g.scope_key = ?")
            params.append(scope_key)
        if status and status != "all":
            clauses.append("g.status = ?")
            params.append(status)
        elif exclude_merged:
            clauses.append("g.status != 'merged'")
        q_s = query.strip()
        if q_s:
            lk = f"%{q_s}%"
            clauses.append(
                "(g.canonical_name LIKE ? OR g.group_code LIKE ? OR EXISTS ("
                "SELECT 1 FROM pi_attr_aliases a WHERE a.group_id = g.id "
                "AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)))"
            )
            params.extend((lk, lk, lk, lk))
        where = "WHERE " + " AND ".join(clauses)
        with closing(store._open_readonly_conn()) as conn:
            tot = int(conn.execute(f"SELECT COUNT(*) FROM pi_attr_groups g {where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT g.id FROM pi_attr_groups g {where} "
                "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            return tot, [str(r[0]) for r in rows]

    total_non_merged, _ = _naive_sql(exclude_merged=True, limit=1, offset=0)
    assert total_non_merged == 4603

    # 1. Pagination parity across first, middle, boundary-spanning, tail, partial-last, out-of-range, filtered
    page_cases = [
        dict(exclude_merged=True, limit=50, offset=0),
        dict(exclude_merged=True, limit=50, offset=total_non_merged // 2),
        dict(exclude_merged=True, limit=50, offset=total_non_merged - 50),
        dict(exclude_merged=True, limit=50, offset=total_non_merged - 17),
        dict(exclude_merged=True, limit=50, offset=total_non_merged + 25),
        dict(attr_code="model_code", exclude_merged=True, limit=50, offset=1500),
        dict(attr_code="model_code", exclude_merged=True, limit=50, offset=3000),
        dict(status="active", limit=50, offset=2000),
        dict(status="active", limit=50, offset=4400),
        dict(status="pending", limit=50, offset=0),
        dict(scope_key=seed_info["largestScopeKey"], exclude_merged=True, limit=25, offset=0),
    ]
    for kwargs in page_cases:
        got = store.list_groups_page(profile_id=pid, **kwargs)
        exp_tot, exp_ids = _naive_sql(**kwargs)
        got_ids = [g["id"] for g in got["groups"]]
        assert got["total"] == exp_tot, f"total mismatch for {kwargs}: {got['total']} != {exp_tot}"
        assert got_ids == exp_ids, f"page IDs mismatch for {kwargs}"

    # 2. Substring search `q` parity across single-char hex (first/mid/tail), 2-char/3-char hex (incl. bisect-merge
    #    with extra aliases), non-hex high-hit, custom code, norm_diff, zero-hit
    with store._lock, closing(store._connect()) as wconn, wconn:
        wconn.execute(
            """
            INSERT INTO pi_attr_aliases (
                id, profile_id, attr_code, scope_key, group_id,
                raw_alias, normalized_alias, source, hit_count, created_at
            ) VALUES ('als_hex3_bisect_check', ?, 'bag_style', '', ?,
                      'ExtraAlias_000_Bisect', 'extraalias_000_bisect', 'nickname', 1, '2026-12-14')
            """,
            (pid, g_shared["id"]),
        )
    q_cases = [
        dict(exclude_merged=True, query="a", limit=50, offset=0),
        dict(exclude_merged=True, query="a", limit=50, offset=2200),
        dict(exclude_merged=True, query="a", limit=50, offset=4400),
        dict(exclude_merged=True, query="0", limit=50, offset=0),
        dict(exclude_merged=True, query="00", limit=50, offset=0),
        dict(exclude_merged=True, query="00", limit=50, offset=1200),
        dict(exclude_merged=True, query="000", limit=50, offset=0),
        dict(exclude_merged=True, query="000", limit=50, offset=50),
        dict(exclude_merged=True, query="af", limit=50, offset=0),
        dict(exclude_merged=True, query="CODE", limit=50, offset=0),
        dict(exclude_merged=True, query="-", limit=50, offset=2000),
        dict(exclude_merged=True, query="CUSTOM_NONHEX_ZZ99", limit=50, offset=0),
        dict(exclude_merged=True, query="alpha beta", limit=50, offset=0),
        dict(exclude_merged=True, scope_key="", query="VELMONT_SCOPED_NICK_88", limit=50, offset=0),
        dict(exclude_merged=True, attr_code="model_code", query="a", limit=50, offset=0),
        dict(status="active", query="a", limit=50, offset=0),
        dict(status="active", query="a", limit=50, offset=2000),
        dict(exclude_merged=True, query="__zero_hit_xyz_999__", limit=50, offset=0),
    ]
    for kwargs in q_cases:
        got = store.list_groups_page(profile_id=pid, **kwargs)
        exp_tot, exp_ids = _naive_sql(**kwargs)
        got_ids = [g["id"] for g in got["groups"]]
        assert got["total"] == exp_tot, f"q total mismatch for {kwargs}: {got['total']} != {exp_tot}"
        assert got_ids == exp_ids, f"q page IDs mismatch for {kwargs}"
        assert store.count_groups(
            profile_id=pid,
            attr_code=kwargs.get("attr_code"),
            scope_key=kwargs.get("scope_key"),
            status=kwargs.get("status"),
            exclude_merged=bool(kwargs.get("exclude_merged", False)),
            query=str(kwargs.get("query") or ""),
        ) == exp_tot

    assert store.list_groups_page(profile_id=pid, exclude_merged=True, query="CUSTOM_NONHEX_ZZ99", limit=10)["groups"][0]["id"] == g_nonhex["id"]
    assert store.list_groups_page(profile_id=pid, exclude_merged=True, query="alpha beta", limit=10)["groups"][0]["id"] == g_normdiff["id"]

    # 2b. Verify canonical_name rename trigger keeps differs_from_canon & alias search 100% consistent!
    store.update_group(g_shared["id"], canonical_name="Renamed Fictional Carryall")
    got_old_alias = store.list_groups_page(profile_id=pid, exclude_merged=True, query="Shared Fictional Tote", limit=10)
    assert got_old_alias["total"] == 1 and got_old_alias["groups"][0]["id"] == g_shared["id"]
    got_new_canon = store.list_groups_page(profile_id=pid, exclude_merged=True, query="Renamed Fictional Carryall", limit=10)
    assert got_new_canon["total"] == 1 and got_new_canon["groups"][0]["id"] == g_shared["id"]

    # 3. Verify measure_s5_pagination_fastapi uses 50 ms for pagination and 200 ms for q cases
    s5_rep = asyncio.run(measure_s5_pagination_fastapi(store, pid, page_size=25, trials=3))
    assert s5_rep["budgetMs"] == 50.0
    assert s5_rep["queryBudgetMs"] == 200.0
    for q_case in ("queryZeroHit", "queryHighFreq", "querySingleCharHighHit", "queryFilteredAttr", "queryFilteredStatus"):
        assert q_case in s5_rep["cases"], f"missing S5 q case: {q_case}"
        assert s5_rep["cases"][q_case]["budgetMs"] == 200.0
        assert s5_rep["cases"][q_case]["verifiedExactTotal"] is True
        assert s5_rep["cases"][q_case]["verifiedOrder"] is True
    assert s5_rep["cases"]["firstPage"]["budgetMs"] == 50.0
    assert s5_rep["cases"]["tailPage"]["budgetMs"] == 50.0

    # 4. Verify pooled RO connections drain cleanly before TRUNCATE checkpoint
    assert store._ro_pool.qsize() >= 1
    cp = store.close_v4_writer(checkpoint_truncate=True)
    assert cp is not None
    assert cp["walBytesAfter"] == 0
    assert store._ro_pool.qsize() == 0
    store.close()


# ------------------------------------------------------------------------------
# Blocker 2 Tests: R6.3 Protections & Official Active Series Protection in R6.5
# ------------------------------------------------------------------------------


def test_blocker2_r65_respects_r63_and_protects_all_active_official_series(tmp_path: Path) -> None:
    lex_dir = _write_fictional_lexicon_bundle(tmp_path / "lex_309", version="3.0.9", include_r65=True)
    lex = load_v4_public_lexicon(lex_dir)

    # Fictional repeated-brand, single-char, digit, connector, protected-generic, and active-synonym series
    must_keep = [
        ("Velmont Velmont", "brand_velmont", "箱包"),
        ("VELMONT VELMONT", "brand_velmont", "腕表"),
        ("Kestrel Kestrel", "brand_kestrel", "箱包"),
        ("Solara Solara", "brand_solara", "箱包"),
        ("Kestrel K", "brand_kestrel", "箱包"),
        ("Velmont 8", "brand_velmont", "腕表"),
        ("Solara de Paris", "brand_solara", "箱包"),
        ("Velmont Classic", "brand_velmont", "箱包"),
        ("鱼鳞纹托特包", "brand_kestrel", "箱包"),
        ("鱼鳞纹托特包", "brand_kestrel", None),  # category=None must still protect category-scoped active series!
        ("Aurora 经典款", "brand_velmont", "箱包"),
        # Pure brand / placeholder / category are NOT R6.5 (handled by R6.1/R3.2/R6.3)
        ("Velmont", "brand_velmont", "箱包"),
        ("墨镜", "brand_solara", "配饰"),
        ("暂无", "brand_velmont", "服装"),
    ]
    for surface, bid, _cat in must_keep:
        flagged, reason = lex.is_r65_non_series(surface, brand_concept_id=bid)
        assert not flagged, f"Official/protected surface {surface!r} was falsely killed by R6.5 ({reason})"

    # True R6.5 non-series (brand logo marks, pattern words, brand + logo/pattern, empty after descriptor strip)
    must_drop = [
        ("双V", "brand_velmont", "箱包"),
        ("VV", "brand_velmont", "箱包"),
        ("Velmont 双V", "brand_velmont", "箱包"),
        ("Velmont Logo", "brand_velmont", "箱包"),
        ("星芒标志", "brand_velmont", "箱包"),
        ("鱼鳞纹", "brand_kestrel", "箱包"),
        ("Kestrel 鱼鳞纹", "brand_kestrel", "箱包"),
        ("波点花纹", "brand_velmont", "箱包"),
        ("经典系列", "brand_velmont", "箱包"),
    ]
    for surface, bid, _cat in must_drop:
        flagged, reason = lex.is_r65_non_series(surface, brand_concept_id=bid)
        assert flagged, f"R6.5 non-series {surface!r} should have been dropped"
        assert reason.startswith("r65_")

    # Verify across ALL active (non-retired) series concepts in official docs/attr-vocab/v3.0.9:
    # ZERO active series surfaces may be falsely killed by is_r65_non_series,
    # while ALL retired canonical series concepts are caught.
    real_lex = load_v4_public_lexicon(Path("docs/attr-vocab/v3.0.9"))
    false_kills: list[tuple[str, str, str]] = []
    active_series_checked = 0
    for cid, ent in real_lex.concepts.items():
        if "series" not in ent.attributes:
            continue
        active_series_checked += 1
        bid = ent.brand_scopes[0] if ent.brand_scopes else None
        for surf in ent.surfaces:
            flagged, reason = real_lex.is_r65_non_series(surf, brand_concept_id=bid)
            if flagged:
                false_kills.append((cid, surf, reason))
    assert active_series_checked > 5000
    assert false_kills == [], f"Active v3.0.9 series falsely killed by R6.5: {false_kills[:10]}"

    # Every repeated-brand official series in v3.0.9 must survive end-to-end M2 grouping
    comp_real = compile_v4_bundle(load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR), lexicon_dir=Path("docs/attr-vocab/v3.0.9"))
    rel_real = build_base_m2_release_from_lexicon(real_lex, profile=comp_real, release_id="rel_v309_check")
    repeated_brand_concepts = []
    for cid, ent in real_lex.concepts.items():
        if "series" not in ent.attributes or not ent.brand_scopes:
            continue
        b_ent = real_lex.concepts.get(ent.brand_scopes[0])
        if b_ent is None:
            continue
        brand_tokens = {s.strip().lower() for s in b_ent.surfaces if s.strip()}
        parts = ent.canonical_label.strip().split()
        if len(parts) == 2 and parts[0].lower() == parts[1].lower() and parts[0].lower() in brand_tokens:
            repeated_brand_concepts.append((ent, b_ent))
    assert len(repeated_brand_concepts) >= 3
    for s_ent, b_ent in repeated_brand_concepts:
        cat = s_ent.categories[0] if s_ent.categories else "箱包"
        item = {
            "recordId": f"chk_{s_ent.concept_id}",
            "sourceDataset": "fictional",
            "status": "ok",
            "category": cat,
            "attributes": {
                "brand": {"code": "brand", "status": "ok", "rawValue": b_ent.canonical_label, "value": b_ent.canonical_label, "conceptId": b_ent.concept_id, "source": "structured", "sourceField": "brand_name", "span": b_ent.canonical_label},
                "series": {"code": "series", "status": "ok", "rawValue": s_ent.canonical_label, "value": s_ent.canonical_label, "conceptId": s_ent.concept_id, "source": "structured", "sourceField": "series_name", "span": s_ent.canonical_label},
            },
            "groups": {},
            "oovEvidences": [],
            "contentHash": "abc123",
        }
        grouped = apply_v4_m2_grouping(
            compiled=comp_real,
            m2_release=rel_real,
            item_result=item,
            field_texts={"brand_name": b_ent.canonical_label, "series_name": s_ent.canonical_label, "title": s_ent.canonical_label},
            binding=None,
        )
        assert grouped["attributes"]["series"]["status"] == "ok", f"Repeated-brand series {s_ent.canonical_label} became {grouped['attributes']['series']}"
        assert grouped["attributes"]["series"]["conceptId"] == s_ent.concept_id


# ------------------------------------------------------------------------------
# Blocker 3 Tests: No Series Rescan False Positives Outside R6.5
# ------------------------------------------------------------------------------


def test_blocker3_no_false_series_rescan_outside_r65_and_boundary_guards(tmp_path: Path) -> None:
    lex_dir = _write_fictional_lexicon_bundle(tmp_path / "lex_309", version="3.0.9", include_r65=True)
    approved_rules = [
        {
            "ruleId": "rule_v_single",
            "attrCode": "series",
            "brandScope": "brand_velmont",
            "surface": "V",
            "targetConceptId": "series_velmont_v",
            "targetCanonicalName": "V",
            "ruleKind": "nickname",
            "applicableCategories": ["箱包", "服装"],
            "allowedFields": ["title", "series_name"],
        },
        {
            "ruleId": "rule_amber_cjk",
            "attrCode": "series",
            "brandScope": "brand_solara",
            "surface": "琥珀",
            "targetConceptId": "series_solara_amber",
            "targetCanonicalName": "琥珀",
            "ruleKind": "nickname",
            "applicableCategories": ["配饰", "箱包"],
            "allowedFields": ["title", "series_name"],
        },
        {
            "ruleId": "rule_basket_nick",
            "attrCode": "series",
            "brandScope": "brand_velmont",
            "surface": "小篮子",
            "targetConceptId": "series_velmont_basket",
            "targetCanonicalName": "Velmont Basket",
            "ruleKind": "nickname",
            "applicableCategories": ["箱包"],
            "allowedFields": ["title", "series_name"],
        },
    ]
    comp, rel = _build_fictional_compiled_and_release(
        lex_dir, release_id="rel_b3_309", approved_rules=approved_rules
    )

    # Case 1: Apparel "Velmont V领针织开衫", structured series="暂无" (placeholder) -> MUST stay MISSING (never "V"!)
    item_vneck = {
        "recordId": "b3_vneck",
        "sourceDataset": "fictional",
        "status": "ok",
        "category": "服装",
        "attributes": {
            "brand": {"code": "brand", "status": "ok", "rawValue": "Velmont", "value": "Velmont", "conceptId": "brand_velmont", "source": "structured", "sourceField": "brand_name", "span": "Velmont"},
            "series": {"code": "series", "status": "missing", "rawValue": None, "value": None, "source": "none"},
        },
        "groups": {},
        "oovEvidences": [],
        "contentHash": "h1",
    }
    res_vneck = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_vneck,
        field_texts={"brand_name": "Velmont", "series_name": "暂无", "title": "Velmont V领针织开衫 黑色"},
        binding=None,
    )
    assert res_vneck["attributes"]["series"]["status"] == "missing"

    # Case 2: Sunglasses "Solara 墨镜 板材 琥珀棕", structured series="墨镜" (category word) -> MUST stay MISSING (never "琥珀"!)
    item_amber = {
        "recordId": "b3_amber",
        "sourceDataset": "fictional",
        "status": "ok",
        "category": "配饰",
        "attributes": {
            "brand": {"code": "brand", "status": "ok", "rawValue": "Solara", "value": "Solara", "conceptId": "brand_solara", "source": "structured", "sourceField": "brand_name", "span": "Solara"},
            "color": {"code": "color", "status": "ok", "rawValue": "琥珀棕", "value": "琥珀棕", "conceptId": "color_amber_brown", "source": "text", "sourceField": "title", "span": "琥珀棕"},
            "material": {"code": "material", "status": "ok", "rawValue": "板材", "value": "板材", "conceptId": "mat_acetate", "source": "text", "sourceField": "title", "span": "板材"},
            "series": {"code": "series", "status": "missing", "rawValue": None, "value": None, "source": "none"},
        },
        "groups": {},
        "oovEvidences": [],
        "contentHash": "h2",
    }
    res_amber = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_amber,
        field_texts={"brand_name": "Solara", "series_name": "墨镜", "title": "Solara 墨镜 板材 琥珀棕"},
        binding=None,
    )
    assert res_amber["attributes"]["series"]["status"] == "missing"

    # Case 2b: Even when color slot was NOT extracted, "琥珀" inside "琥珀棕" (spaced OR unspaced CJK title)
    # is blocked by lexicon modifier-prefix guard!
    item_amber_no_color = deepcopy(item_amber)
    item_amber_no_color["attributes"].pop("color")
    res_amber2 = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_amber_no_color,
        field_texts={"brand_name": "Solara", "series_name": "墨镜", "title": "Solara 墨镜 板材 琥珀棕"},
        binding=None,
    )
    assert res_amber2["attributes"]["series"]["status"] == "missing"

    res_amber_unspaced = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=deepcopy(item_amber_no_color),
        field_texts={"brand_name": "Solara", "series_name": "墨镜", "title": "Solara板材琥珀棕墨镜"},
        binding=None,
    )
    assert res_amber_unspaced["attributes"]["series"]["status"] == "missing"

    res_vneck_unspaced = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=deepcopy(item_vneck),
        field_texts={"brand_name": "Velmont", "series_name": "暂无", "title": "VelmontV领针织开衫黑色"},
        binding=None,
    )
    assert res_vneck_unspaced["attributes"]["series"]["status"] == "missing"

    # Case 3: Approved nickname "小篮子" in "Velmont 小篮子黑色手提包" STILL matches cleanly
    item_basket = {
        "recordId": "b3_basket",
        "sourceDataset": "fictional",
        "status": "ok",
        "category": "箱包",
        "attributes": {
            "brand": {"code": "brand", "status": "ok", "rawValue": "Velmont", "value": "Velmont", "conceptId": "brand_velmont", "source": "structured", "sourceField": "brand_name", "span": "Velmont"},
            "color": {"code": "color", "status": "ok", "rawValue": "黑色", "value": "黑色", "conceptId": "color_black", "source": "text", "sourceField": "title", "span": "黑色"},
            "series": {"code": "series", "status": "missing", "rawValue": None, "value": None, "source": "none"},
        },
        "groups": {},
        "oovEvidences": [],
        "contentHash": "h3",
    }
    res_basket = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_basket,
        field_texts={"brand_name": "Velmont", "title": "Velmont 小篮子黑色手提包"},
        binding=None,
    )
    assert res_basket["attributes"]["series"]["status"] == "ok"
    assert res_basket["attributes"]["series"]["conceptId"] == "series_velmont_basket"

    # Case 4: R6.5 discard with NO other M1 candidate MUST NOT scan fields to invent a bogus series ("V" from "V领")!
    item_r65_only = {
        "recordId": "b3_r65_vneck",
        "sourceDataset": "fictional",
        "status": "ok",
        "category": "服装",
        "attributes": {
            "brand": {"code": "brand", "status": "ok", "rawValue": "Velmont", "value": "Velmont", "conceptId": "brand_velmont", "source": "structured", "sourceField": "brand_name", "span": "Velmont"},
            "series": {"code": "series", "status": "ok", "rawValue": "双V", "value": "双V", "conceptId": "series_velmont_vv_retired", "source": "structured", "sourceField": "series_name", "span": "双V"},
        },
        "groups": {},
        "oovEvidences": [],
        "contentHash": "h4",
    }
    res_r65 = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_r65_only,
        field_texts={"brand_name": "Velmont", "series_name": "双V", "title": "Velmont V领针织开衫 双V装饰"},
        binding=None,
    )
    assert res_r65["attributes"]["series"]["status"] == "missing"

    # Case 5: R6.5 discard WITH an existing M1 conflicting formal candidate promotes THAT existing candidate!
    item_r65_conflict = {
        "recordId": "b3_r65_conflict",
        "sourceDataset": "fictional",
        "status": "ok",
        "category": "箱包",
        "attributes": {
            "brand": {"code": "brand", "status": "ok", "rawValue": "Velmont", "value": "Velmont", "conceptId": "brand_velmont", "source": "structured", "sourceField": "brand_name", "span": "Velmont"},
            "series": {
                "code": "series",
                "status": "unverifiable",
                "rawValue": None,
                "value": None,
                "source": "conflict",
                "conflictingValues": ["双V", "Aurora"],
            },
        },
        "groups": {},
        "oovEvidences": [],
        "contentHash": "h5",
    }
    res_conflict = apply_v4_m2_grouping(
        compiled=comp,
        m2_release=rel,
        item_result=item_r65_conflict,
        field_texts={"brand_name": "Velmont", "series_name": "双V", "title": "Velmont Aurora 经典手袋"},
        binding=None,
    )
    assert res_conflict["attributes"]["series"]["status"] == "ok"
    assert res_conflict["attributes"]["series"]["conceptId"] == "series_velmont_aurora"


# ------------------------------------------------------------------------------
# Blocker 4 Tests: WAL Checkpoints Strictly Outside Chunk Write Timing
# ------------------------------------------------------------------------------


def test_blocker4_wal_checkpoint_never_counted_in_chunk_cpu_or_wall(tmp_path: Path) -> None:
    store = ProductIntelStore(tmp_path / "wal_timing_store")
    store.configure_v4_writer(synchronous="FULL", checkpoint_interval_chunks=2)
    bundle = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    rel = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled, release_id="rel_wal_b4")
    cat = next(c for c, b in compiled.branches_by_category.items() if not b.terminal)

    # Wrap checkpoint_wal to burn ~40ms of CPU so any leakage into chunk timers is immediately caught!
    orig_cp = store.checkpoint_wal
    cp_calls: list[str] = []

    def _slow_cp(mode: str = "PASSIVE") -> dict[str, Any]:
        cp_calls.append(mode)
        t_end = time.process_time() + 0.04
        while time.process_time() < t_end:
            pass
        return orig_cp(mode=mode)

    store.checkpoint_wal = _slow_cp  # type: ignore[method-assign]

    def _chunk_entries(tag: str) -> list[dict[str, Any]]:
        out = []
        for i in range(4):
            mc = f"FICT-{tag}-{i}"
            out.append(
                {
                    "result": {
                        "recordId": f"rec_{tag}_{i}",
                        "sourceDataset": "fictional",
                        "status": "ok",
                        "category": cat,
                        "attributes": {
                            "model_code": {
                                "code": "model_code",
                                "status": "ok",
                                "rawValue": mc,
                                "value": mc,
                                "parsedValue": mc,
                                "source": "structured",
                                "sourceField": "model_code",
                                "span": mc,
                            }
                        },
                        "groups": {},
                        "oovEvidences": [],
                        "matchedNodePath": [],
                        "calls": {"calls9bText": 0, "calls9bVisual": 0, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
                        "spanStats": {"checked": 1, "directHit": 1, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
                        "contentHash": hashlib.sha256(mc.encode()).hexdigest()[:16],
                        "latencyMs": 0.0,
                        "trace": {"engine": "v4"},
                    },
                    "fieldTexts": {"title": mc, "model_code": mc},
                    "images": [],
                    "binding": None,
                    "sourceRevision": "v1",
                }
            )
        return out

    try:
        # 1. Default mode (defer_wal_checkpoint=False): checkpoint fires on chunk 2,
        #    BUT chunk CPU/wall timers MUST exclude the 40ms checkpoint!
        _, st1 = finalize_and_persist_v4_chunk(
            compiled=compiled, extracted_entries=_chunk_entries("a1"), m2_release=rel, store=store, persist_result=True, compact_trace=True, seed_declared_groups=True
        )
        assert "walCheckpoints" not in st1
        assert cp_calls == []

        _, st2 = finalize_and_persist_v4_chunk(
            compiled=compiled, extracted_entries=_chunk_entries("a2"), m2_release=rel, store=store, persist_result=True, compact_trace=True, seed_declared_groups=False
        )
        assert cp_calls == ["PASSIVE"]
        assert len(st2.get("walCheckpoints") or []) == 1
        assert st2["ledgerCommitCpuMs"] < 25.0, f"Checkpoint leaked into ledgerCommitCpuMs: {st2['ledgerCommitCpuMs']}"
        assert st2["groupingAndLedgerCpuMs"] < 25.0, f"Checkpoint leaked into groupingAndLedgerCpuMs: {st2['groupingAndLedgerCpuMs']}"

        # 2. Deferred mode (defer_wal_checkpoint=True): zero checkpoints inside chunks; runs explicitly between chunks!
        cp_calls.clear()
        _, st3 = finalize_and_persist_v4_chunk(
            compiled=compiled, extracted_entries=_chunk_entries("b1"), m2_release=rel, store=store, persist_result=True, compact_trace=True, defer_wal_checkpoint=True
        )
        _, st4 = finalize_and_persist_v4_chunk(
            compiled=compiled, extracted_entries=_chunk_entries("b2"), m2_release=rel, store=store, persist_result=True, compact_trace=True, defer_wal_checkpoint=True
        )
        assert cp_calls == []
        assert "walCheckpoints" not in st3 and "walCheckpoints" not in st4
        assert st4["groupingAndLedgerCpuMs"] < 25.0

        cp_between = store.maybe_checkpoint_wal(mode="PASSIVE", advance_counter=False)
        assert cp_between is not None
        assert cp_between["mode"] == "PASSIVE"
        assert cp_calls == ["PASSIVE"]
    finally:
        store.checkpoint_wal = orig_cp  # type: ignore[method-assign]

    cp_end = store.close_v4_writer(checkpoint_truncate=True)
    assert cp_end is not None and cp_end["walBytesAfter"] == 0
    a10 = score_a10(export_ledger_snapshot_from_sqlite(store.db_path, profile_id=profile["id"]))
    assert a10["status"] == "pass" and a10["drift_groups"] == 0
    store.close()


# ------------------------------------------------------------------------------
# Mandatory Non-Regression Proof: Fictional Product 3.0.8 vs 3.0.9 Differential
# ------------------------------------------------------------------------------


def test_fictional_differential_308_vs_309_only_r65_items_change(tmp_path: Path) -> None:
    lex308_dir = _write_fictional_lexicon_bundle(tmp_path / "lex_308", version="3.0.8", include_r65=False)
    lex309_dir = _write_fictional_lexicon_bundle(tmp_path / "lex_309", version="3.0.9", include_r65=True)
    comp308, rel308 = _build_fictional_compiled_and_release(lex308_dir, release_id="rel_fict_308")
    comp309, rel309 = _build_fictional_compiled_and_release(lex309_dir, release_id="rel_fict_309")

    # Comprehensive fictional matrix covering every required series shape:
    # (case_id, category, brand_text, series_text, title_text, expect_r65_change, expected_309_status, expected_309_cid)
    matrix: list[tuple[str, str, str, str, str, bool, str, str | None]] = [
        # 1. Placeholders (MUST stay identical to 3.0.8 -> MISSING)
        ("ph_zanwu_vneck", "服装", "Velmont", "暂无", "Velmont V领针织开衫 黑色", False, "missing", None),
        ("ph_wu_amber", "配饰", "Solara", "无", "Solara 墨镜 板材 琥珀棕", False, "missing", None),
        ("ph_qita_bag", "箱包", "Kestrel", "其他", "Kestrel 黑色牛皮手提包", False, "missing", None),
        ("ph_dash_watch", "腕表", "Velmont", "-", "Velmont 精钢腕表 黑色表盘", False, "missing", None),
        ("ph_classic_kw", "箱包", "Velmont", "经典款", "Velmont 黑色手提包", False, "missing", None),
        # 2. Category words (MUST stay identical to 3.0.8 -> MISSING)
        ("cat_sunglasses_amber", "配饰", "Solara", "墨镜", "Solara 墨镜 板材 琥珀棕", False, "missing", None),
        ("cat_handbag", "箱包", "Velmont", "手提包", "Velmont 牛皮手提包 黑色", False, "missing", None),
        ("cat_watch", "腕表", "Kestrel", "腕表", "Kestrel 精钢腕表", False, "missing", None),
        ("cat_dress_vneck", "服装", "Velmont", "连衣裙", "Velmont V领连衣裙 黑色", False, "missing", None),
        # 3. Brand name alone (MUST stay identical to 3.0.8 -> MISSING)
        ("brand_only_v", "箱包", "Velmont", "Velmont", "Velmont 黑色牛皮手提包", False, "missing", None),
        ("brand_only_k", "配饰", "Kestrel", "Kestrel", "Kestrel 墨镜 板材", False, "missing", None),
        ("brand_only_s", "箱包", "Solara", "Solara", "Solara 黑色手袋", False, "missing", None),
        # 4. Repeated brand official series ("X X") (MUST survive identically in 3.0.9!)
        ("rep_brand_velmont", "箱包", "Velmont", "Velmont Velmont", "Velmont Velmont 黑色手提包", False, "ok", "series_velmont_velmont"),
        ("rep_brand_kestrel", "配饰", "Kestrel", "Kestrel Kestrel", "Kestrel Kestrel 墨镜", False, "ok", "series_kestrel_kestrel"),
        ("rep_brand_solara", "箱包", "Solara", "Solara Solara", "Solara Solara 牛皮手袋", False, "ok", "series_solara_solara"),
        ("rep_brand_in_title", "箱包", "Velmont", "", "Velmont Velmont 黑色手袋", False, "ok", "series_velmont_velmont"),
        # 5. Single-letter series & R6.3 protected forms (MUST stay identical to 3.0.8!)
        ("single_letter_struct_v", "箱包", "Velmont", "V", "Velmont V 黑色手提包", False, "ok", "series_velmont_v"),
        ("single_letter_brand_k", "箱包", "Kestrel", "Kestrel K", "Kestrel K 牛皮手提包", False, "ok", "series_kestrel_k"),
        ("single_letter_empty_vneck", "服装", "Velmont", "", "Velmont V领针织开衫 黑色", False, "missing", None),
        ("single_letter_unspaced_vneck", "服装", "Velmont", "暂无", "VelmontV领针织开衫黑色", False, "missing", None),
        ("r63_digit_series", "腕表", "Velmont", "Velmont 8", "Velmont 8 精钢腕表", False, "ok", "series_velmont_8"),
        ("r63_connector_series", "箱包", "Solara", "Solara de Paris", "Solara de Paris 牛皮手袋", False, "ok", "series_solara_de_paris"),
        ("r63_generic_series", "箱包", "Velmont", "Velmont Classic", "Velmont Classic 手提包", False, "ok", "series_velmont_classic"),
        # 6. Color / material prefix edge cases (MUST stay identical to 3.0.8!)
        ("color_prefix_empty", "配饰", "Solara", "", "Solara 板材 琥珀棕 墨镜", False, "missing", None),
        ("color_prefix_unspaced", "配饰", "Solara", "墨镜", "Solara板材琥珀棕墨镜", False, "missing", None),
        ("color_prefix_exact_series", "配饰", "Solara", "琥珀", "Solara 琥珀 墨镜 黑色", False, "ok", "series_solara_amber"),
        ("mat_only_series", "箱包", "Velmont", "", "Velmont 小牛皮 黑色 手提包", False, "missing", None),
        # 7. Official series with descriptors & active pattern-containing synonym (MUST stay identical!)
        ("official_desc_classic", "箱包", "Velmont", "Aurora 经典款", "Velmont Aurora 经典款 黑色牛皮手提包", False, "ok", "series_velmont_aurora"),
        ("official_desc_mini", "箱包", "Kestrel", "Horizon 迷你", "Kestrel Horizon 迷你 手提包", False, "ok", "series_kestrel_horizon"),
        ("official_desc_logo_mod", "箱包", "Velmont", "Aurora 金属标志款", "Velmont Aurora 金属标志款 手提包", False, "ok", "series_velmont_aurora"),
        ("official_active_pat_syn", "箱包", "Kestrel", "鱼鳞纹托特包", "Kestrel 鱼鳞纹托特包 黑色", False, "ok", "series_kestrel_scale_tote"),
        # 8. Standalone logo marks (MUST hit R6.5 in 3.0.9 -> change to MISSING!)
        ("r65_logo_vv", "箱包", "Velmont", "双V", "Velmont 双V 黑色手提包", True, "missing", None),
        ("r65_logo_vv_ascii", "箱包", "Velmont", "VV", "Velmont VV 牛皮手袋", True, "missing", None),
        ("r65_logo_brand_plus", "箱包", "Velmont", "Velmont 双V", "Velmont 双V 手提包", True, "missing", None),
        ("r65_logo_generic_brand", "箱包", "Velmont", "Velmont Logo", "Velmont Logo 黑色手提包", True, "missing", None),
        ("r65_logo_star_mark", "箱包", "Velmont", "星芒标志", "Velmont 星芒标志 手提包", True, "missing", None),
        ("r65_logo_title_only", "箱包", "Velmont", "", "Velmont 双V 黑色手提包", True, "missing", None),
        # 9. Standalone pattern words (MUST hit R6.5 in 3.0.9 -> change to MISSING!)
        ("r65_pat_fishscale", "箱包", "Kestrel", "鱼鳞纹", "Kestrel 鱼鳞纹 手提包", True, "missing", None),
        ("r65_pat_brand_fishscale", "箱包", "Kestrel", "Kestrel 鱼鳞纹", "Kestrel 鱼鳞纹 黑色手袋", True, "missing", None),
        ("r65_pat_polkadot_removed_syn", "箱包", "Velmont", "波点花纹", "Velmont 波点花纹 黑色手提包", True, "missing", None),
        # 10. Structured vs title conflict
        # 10a. Two valid official series conflict -> stays unverifiable in BOTH 3.0.8 and 3.0.9!
        ("conflict_two_valid", "箱包", "Velmont", "Aurora", "Velmont Velmont Basket 黑色手提包", False, "unverifiable", None),
        # 10b. Structured R6.5 logo vs title official series -> hits R6.5 in 3.0.9 and resolves to official series!
        ("conflict_r65_vs_aurora", "箱包", "Velmont", "双V", "Velmont Aurora 黑色手提包", True, "ok", "series_velmont_aurora"),
        ("conflict_aurora_vs_r65_title", "箱包", "Velmont", "Aurora", "Velmont 双V 黑色手提包", True, "ok", "series_velmont_aurora"),
        ("conflict_r65_pat_vs_horizon", "箱包", "Kestrel", "鱼鳞纹", "Kestrel Horizon 黑色手提包", True, "ok", "series_kestrel_horizon"),
        ("conflict_r65_logo_vs_r65_pat", "箱包", "Velmont", "双V", "Velmont 鱼鳞纹 黑色手提包", True, "missing", None),
    ]

    async def _run_all() -> None:
        settings = {
            **deepcopy(DEFAULT_MODEL_SETTINGS),
            "defaultModel": {
                **DEFAULT_MODEL_SETTINGS["defaultModel"],
                "baseUrl": "http://mock.offline.local/v1",
                "model": "mock-9b",
            },
            "advancedModel": {
                **DEFAULT_MODEL_SETTINGS["advancedModel"],
                "enabled": False,
                "baseUrl": "",
                "model": "",
            },
        }
        mc = ModelClient(settings=settings, transport=MockModelTransport(record_requests=False), pool_transport=True)
        sem1 = asyncio.Semaphore(1)
        sem2 = asyncio.Semaphore(1)
        non_r65_checked = 0
        r65_changed = 0
        try:
            for case_id, cat, brand_txt, series_txt, title_txt, expect_change, exp_309_st, exp_309_cid in matrix:
                rec = {
                    "recordId": case_id,
                    "sourceDataset": "fictional",
                    "text": title_txt,
                    "item": {
                        "category_name": cat,
                        "brand_name": brand_txt,
                        "series_name": series_txt,
                        "title": title_txt,
                    },
                    "images": [],
                }
                e8 = await _extract_single_v4_m1(
                    compiled=comp308, record=rec, model_client=mc,
                    http_client=None, sem_primary=sem1, sem_secondary=sem2, allow_visual_routing=False,
                )
                r8 = apply_v4_m2_grouping(
                    compiled=comp308, m2_release=rel308,
                    item_result=deepcopy(e8["result"]), field_texts=e8["fieldTexts"], binding=e8["binding"],
                )
                # Verify BOTH M2-only (republish on 3.0.8 M1) AND full M1(3.0.9)+M2(3.0.9)
                r9_m2 = apply_v4_m2_grouping(
                    compiled=comp308, m2_release=rel309,
                    item_result=deepcopy(e8["result"]), field_texts=e8["fieldTexts"], binding=e8["binding"],
                )
                e9 = await _extract_single_v4_m1(
                    compiled=comp309, record=rec, model_client=mc,
                    http_client=None, sem_primary=sem1, sem_secondary=sem2, allow_visual_routing=False,
                )
                r9_full = apply_v4_m2_grouping(
                    compiled=comp309, m2_release=rel309,
                    item_result=e9["result"], field_texts=e9["fieldTexts"], binding=e9["binding"],
                )

                def _sig(r: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
                    s = (r.get("attributes") or {}).get("series") or {}
                    g = (r.get("groups") or {}).get("series") or {}
                    return (str(s.get("status") or "missing"), s.get("conceptId"), s.get("value"), g.get("groupCode"))

                sig8 = _sig(r8)
                sig9_m2 = _sig(r9_m2)
                sig9_full = _sig(r9_full)

                assert sig9_full[0] == exp_309_st, f"{case_id}: expected 3.0.9 status={exp_309_st}, got {sig9_full}"
                assert sig9_full[1] == exp_309_cid, f"{case_id}: expected 3.0.9 cid={exp_309_cid}, got {sig9_full}"
                assert sig9_m2[0] == exp_309_st, f"{case_id} (M2-only): expected 3.0.9 status={exp_309_st}, got {sig9_m2}"
                assert sig9_m2[1] == exp_309_cid, f"{case_id} (M2-only): expected 3.0.9 cid={exp_309_cid}, got {sig9_m2}"

                if not expect_change:
                    non_r65_checked += 1
                    assert sig9_full == sig8, f"Non-R6.5 case {case_id} changed (full): 3.0.8={sig8} vs 3.0.9={sig9_full}"
                    assert sig9_m2 == sig8, f"Non-R6.5 case {case_id} changed (M2-only): 3.0.8={sig8} vs 3.0.9={sig9_m2}"
                else:
                    r65_changed += 1
                    assert sig9_full != sig8, f"R6.5 case {case_id} did not change: 3.0.8={sig8} vs 3.0.9={sig9_full}"
                    assert sig9_m2 != sig8, f"R6.5 case {case_id} (M2-only) did not change: 3.0.8={sig8} vs 3.0.9={sig9_m2}"
        finally:
            await mc.aclose()

        assert non_r65_checked >= 29
        assert r65_changed >= 11

    asyncio.run(_run_all())
