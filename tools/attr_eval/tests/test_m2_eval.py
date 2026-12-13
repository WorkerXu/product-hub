"""Unit tests for M2 evaluation extensions (v3.0.8 equivalence folding, A12 scoring & material checks, A10 shared style scope)."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    is_legal_alias_group_scope,
)
from tools.attr_eval.cli import main as cli_main
from tools.attr_eval.lexicon import (
    ConceptLexicon,
    LexiconValidationError,
    compute_lexicon_content_sha256,
    load_equivalence_table,
    load_lexicon,
    parse_equivalence_table,
)
from tools.attr_eval.normalize import NORMALIZATION_VERSION
from tools.attr_eval.schema import (
    load_a12_cases,
    load_gold_jsonl,
    load_group_index,
    load_predictions_jsonl,
    parse_a12_cases,
    parse_group_index,
)
from tools.attr_eval.score import evaluate_suite, score_a6_a7, score_a10, score_a12

REPO_ROOT = Path(__file__).resolve().parents[3]
V307_DIR = REPO_ROOT / "docs" / "attr-vocab" / "v3"
V308_DIR = REPO_ROOT / "docs" / "attr-vocab" / "v3.0.8"


def _make_synthetic_bundle_payload() -> dict:
    """Create a purely fictional `attr-lexicon-v3` payload supporting multi-brand series equivalence & shared bag_style."""
    concepts = [
        {
            "concept_id": "cat_watch",
            "canonical_label": "腕表",
            "attributes": ["category"],
            "categories": ["腕表"],
        },
        {
            "concept_id": "cat_bag",
            "canonical_label": "箱包",
            "attributes": ["category"],
            "categories": ["箱包"],
        },
        {
            "concept_id": "brand_alpha",
            "canonical_label": "AlphaBrand",
            "attributes": ["brand"],
            "categories": ["腕表", "箱包"],
        },
        {
            "concept_id": "brand_beta",
            "canonical_label": "BetaBrand",
            "attributes": ["brand"],
            "categories": ["腕表", "箱包"],
        },
        {
            "concept_id": "brand_gamma",
            "canonical_label": "GammaBrand",
            "attributes": ["brand"],
            "categories": ["腕表", "箱包"],
        },
        {
            "concept_id": "bag_style_handbag",
            "canonical_label": "手提包",
            "attributes": ["bag_style"],
            "categories": ["箱包"],
        },
        {
            "concept_id": "series_alpha_中文潜",
            "canonical_label": "潜航者",
            "attributes": ["series"],
            "categories": ["腕表"],
            "brand_concept_id": "brand_alpha",
        },
        {
            "concept_id": "series_alpha_sub",
            "canonical_label": "Aquarius",
            "attributes": ["series"],
            "categories": ["腕表"],
            "brand_concept_id": "brand_alpha",
        },
        {
            "concept_id": "series_beta_dive",
            "canonical_label": "DeepSeaX",
            "attributes": ["series"],
            "categories": ["腕表"],
            "brand_concept_id": "brand_beta",
        },
        {
            "concept_id": "series_alpha_basket",
            "canonical_label": "BasketLock",
            "attributes": ["series"],
            "categories": ["箱包"],
            "brand_concept_id": "brand_alpha",
        },
        {
            "concept_id": "series_beta_tote",
            "canonical_label": "ToniBucket",
            "attributes": ["series"],
            "categories": ["箱包"],
            "brand_concept_id": "brand_beta",
        },
        {
            "concept_id": "mat_leather",
            "canonical_label": "皮革",
            "attributes": ["material"],
            "categories": ["箱包"],
        },
        {
            "concept_id": "mat_calf",
            "canonical_label": "小牛皮",
            "attributes": ["material"],
            "categories": ["箱包"],
            "parent_concept_id": "mat_leather",
        },
    ]
    expressions = [
        {"surface": "菜篮子", "concept_id": "bag_style_handbag"},
        {"surface": "海蛟", "concept_id": "series_alpha_中文潜", "brand_concept_id": "brand_alpha"},
        {"surface": "海蛟", "concept_id": "series_beta_dive", "brand_concept_id": "brand_beta"},
        {"surface": "菜篮子", "concept_id": "series_alpha_basket", "brand_concept_id": "brand_alpha"},
        {"surface": "菜篮子", "concept_id": "series_beta_tote", "brand_concept_id": "brand_beta"},
    ]
    payload = {
        "schema_version": "attr-lexicon-v3",
        "lexicon_version": "3.0.8",
        "normalization_version": NORMALIZATION_VERSION,
        "concepts": concepts,
        "expressions": expressions,
    }
    payload["content_sha256"] = compute_lexicon_content_sha256(payload)
    return payload


def _make_synthetic_bundle() -> tuple[ConceptLexicon, dict]:
    lex = ConceptLexicon(_make_synthetic_bundle_payload(), verify_sha256=True)
    eq_raw = {
        "version": "3.0.8",
        "groups": [
            {
                "group_id": "EQ_SYN_1",
                "attr": "series",
                "brand_scope": "brand_alpha",
                "primary_id": "series_alpha_中文潜",
                "member_ids": ["series_alpha_中文潜", "series_alpha_sub"],
            }
        ],
    }
    return lex, eq_raw


def _make_v3_gold_row(
    idx: int,
    *,
    cat_cid: str,
    brand_cid: str,
    series_cid: str,
    dataset_name: str = "xbiao_watch_products",
) -> dict:
    rec_id = f"rec_{idx:08x}"
    return {
        "schema_version": "3.0.0",
        "record_id": rec_id,
        "dataset_name": dataset_name,
        "is_hard_negative": False,
        "category": {
            "status": "ok",
            "concept_id": cat_cid,
            "text_evidences": [
                {
                    "source_type": "text",
                    "json_pointer": "/title",
                    "verbatim_fragment": "synthetic",
                    "occurrence_index": 0,
                }
            ],
            "image_evidences": [],
        },
        "attributes": {
            "brand": {
                "status": "ok",
                "concept_id": brand_cid,
                "text_evidences": [
                    {
                        "source_type": "text",
                        "json_pointer": "/title",
                        "verbatim_fragment": "brand",
                        "occurrence_index": 0,
                    }
                ],
                "image_evidences": [],
            },
            "series": {
                "status": "ok",
                "concept_id": series_cid,
                "text_evidences": [
                    {
                        "source_type": "text",
                        "json_pointer": "/title",
                        "verbatim_fragment": "series",
                        "occurrence_index": 0,
                    }
                ],
                "image_evidences": [],
            },
        },
    }


def _make_pred_map(rows: list[dict], lexicon: ConceptLexicon) -> dict:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "preds.jsonl"
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return load_predictions_jsonl(p, lexicon=lexicon)


class TestM2VocabEquivalenceAndEval(unittest.TestCase):
    def test_v308_alignment_gucci_dive_and_equivalence_table(self) -> None:
        cp = subprocess.run(
            [
                sys.executable,
                str(V308_DIR / "check_alignment.py"),
                "--public-dir",
                str(V308_DIR),
                "--guide",
                str(V308_DIR / "GUIDE_TEMPLATE.md"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertIn("equivalence_table(594 groups, 1333 concepts)", cp.stdout)
        self.assertIn("PASSED (0 errors)", cp.stdout)

        # Ensure v3 (3.0.7) manifest & conventions remain intact
        man307 = json.loads((V307_DIR / "manifest.json").read_text(encoding="utf-8"))
        man308 = json.loads((V308_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man307["version"], "3.0.7")
        self.assertEqual(man308["version"], "3.0.8")
        self.assertNotIn("equivalence.json", man307["files"])
        self.assertIn("equivalence.json", man308["files"])

        lex308 = load_lexicon(V308_DIR)
        self.assertEqual(lex308.lexicon_version, "3.0.8")

        # Gucci DIVE bare "水鬼" requires Gucci brand scope in 3.0.8
        self.assertEqual(lex308.lookup("series", "水鬼", category="腕表").reason, "ambiguous_brand_required")
        self.assertEqual(
            lex308.lookup("series", "水鬼", category="腕表", brand_concept_id="brand_rolex").reason,
            "scope_mismatch",
        )
        ok_gucci = lex308.lookup("series", "水鬼", category="腕表", brand_concept_id="brand_gucci")
        self.assertTrue(ok_gucci.matched)
        self.assertEqual(ok_gucci.concept_id, "series_gucci_dive")

        eq = load_equivalence_table(V308_DIR / "equivalence.json", lexicon=lex308)
        self.assertEqual(len(eq.groups), 594)
        self.assertEqual(len(eq.concept_to_primary), 1333)
        self.assertEqual(eq.fold("series_rolex_submariner"), "series_rolex_潜航者型")
        self.assertEqual(eq.fold("shape_rectangular"), "shape_rectangle")

    def test_equivalence_table_validation_rejections(self) -> None:
        lex, _ = _make_synthetic_bundle()
        bad_pending = {
            "version": "3.0.8",
            "groups": [],
            "pending_review": [{"pending_id": "PD_1"}],
        }
        with self.assertRaises(LexiconValidationError):
            parse_equivalence_table(bad_pending, lexicon=lex)

        bad_cross_brand = {
            "version": "3.0.8",
            "groups": [
                {
                    "group_id": "EQ_BAD_BRAND",
                    "attr": "series",
                    "primary_id": "series_alpha_sub",
                    "member_ids": ["series_alpha_sub", "series_beta_dive"],
                }
            ],
        }
        with self.assertRaises(LexiconValidationError):
            parse_equivalence_table(bad_cross_brand, lexicon=lex)

        bad_hierarchy = {
            "version": "3.0.8",
            "groups": [
                {
                    "group_id": "EQ_BAD_HIER",
                    "attr": "material",
                    "primary_id": "mat_leather",
                    "member_ids": ["mat_leather", "mat_calf"],
                }
            ],
        }
        with self.assertRaises(LexiconValidationError):
            parse_equivalence_table(bad_hierarchy, lexicon=lex)

        bad_cycle = {
            "version": "3.0.8",
            "groups": [
                {
                    "group_id": "EQ_C1",
                    "attr": "series",
                    "primary_id": "series_alpha_中文潜",
                    "member_ids": ["series_alpha_中文潜", "series_alpha_sub"],
                },
                {
                    "group_id": "EQ_C2",
                    "attr": "series",
                    "primary_id": "series_alpha_sub",
                    "member_ids": ["series_alpha_sub", "series_alpha_中文潜"],
                },
            ],
        }
        with self.assertRaises(LexiconValidationError):
            parse_equivalence_table(bad_cycle, lexicon=lex)

    def test_equivalence_keeps_a2_a3_a5_invariant_and_folds_a6_a7(self) -> None:
        lex, eq_raw = _make_synthetic_bundle()
        eq = parse_equivalence_table(eq_raw, lexicon=lex)

        gold_rows = []
        pred_rows = []
        # 10 items with gold=series_alpha_sub; first 9 predict exact Aquarius, 10th predicts Chinese equivalent 潜航者
        for i in range(1, 11):
            is_tenth = i == 10
            gold_rows.append(
                _make_v3_gold_row(i, cat_cid="cat_watch", brand_cid="brand_alpha", series_cid="series_alpha_sub")
            )
            pred_rows.append(
                {
                    "record_id": f"rec_{i:08x}",
                    "item_status": "ok",
                    "category": "腕表",
                    "attributes": {"brand": "AlphaBrand", "series": "潜航者" if is_tenth else "Aquarius"},
                    "groups": {"brand": "g_brand_alpha", "series": "g_series_alpha_aqua"},
                }
            )
        # 11th item has gold=series_alpha_中文潜 in SAME physical group (tests A6 merge + A7 single concept pair)
        gold_rows.append(
            _make_v3_gold_row(11, cat_cid="cat_watch", brand_cid="brand_alpha", series_cid="series_alpha_中文潜")
        )
        pred_rows.append(
            {
                "record_id": f"rec_{11:08x}",
                "item_status": "ok",
                "category": "腕表",
                "attributes": {"brand": "AlphaBrand", "series": "潜航者"},
                "groups": {"brand": "g_brand_alpha", "series": "g_series_alpha_aqua"},
            }
        )

        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "gold.jsonl"
            pp = Path(td) / "pred.jsonl"
            eqp = Path(td) / "equivalence.json"
            gp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in gold_rows) + "\n", encoding="utf-8")
            pp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in pred_rows) + "\n", encoding="utf-8")
            eqp.write_text(json.dumps(eq_raw, ensure_ascii=False), encoding="utf-8")

            gold = load_gold_jsonl(gp, lexicon=lex)
            preds = load_predictions_jsonl(pp, lexicon=lex)

            # Verify load_gold_jsonl & resolve_concept_id never rewrite concept_ids
            self.assertEqual(gold[0].attributes["series"].concept_id, "series_alpha_sub")
            self.assertEqual(lex.resolve_concept_id("series", "series_alpha_sub"), "series_alpha_sub")

            rep_no_eq = evaluate_suite(lexicon=lex, gold_records=gold, predictions=preds, min_support=10)
            rep_with_eq = evaluate_suite(
                lexicon=lex, gold_records=gold, predictions=preds, min_support=10, equivalence=eq
            )

            # A1, A2, A3, A5 MUST be bit-for-bit identical (10th item still wrong in A2!)
            for metric_key in ("A1", "A2", "A3", "A4", "A5"):
                self.assertEqual(rep_no_eq["metrics"][metric_key], rep_with_eq["metrics"][metric_key])
            # In A2, series cell for watch had 1 mismatch out of 11 -> failed both ways
            watch_series_cell = rep_with_eq["metrics"]["A2"]["cells"]["腕表.series"]
            self.assertEqual(watch_series_cell["correct"], 10)
            self.assertEqual(watch_series_cell["answered"], 11)
            self.assertEqual(watch_series_cell["status"], "fail")

            # Also verify CLI --equivalence matches evaluate_suite
            lex_p = Path(td) / "concepts.json"
            lex_p.write_text(json.dumps(_make_synthetic_bundle_payload(), ensure_ascii=False), encoding="utf-8")
            cli_out = Path(td) / "cli_eq.json"
            rc_cli = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(lex_p),
                    "--gold",
                    str(gp),
                    "--predictions",
                    str(pp),
                    "--equivalence",
                    str(eqp),
                    "--out-json",
                    str(cli_out),
                ]
            )
            self.assertEqual(rc_cli, 2)  # A2 failed due to 10/11 (< 95%)
            cli_rep = json.loads(cli_out.read_text(encoding="utf-8"))
            self.assertEqual(cli_rep["metrics"]["A2"], rep_no_eq["metrics"]["A2"])
            self.assertEqual(cli_rep["metrics"]["A6"]["wrong_merge_groups"], 0)
            self.assertEqual(cli_rep["metrics"]["A7"]["split_pairs"], 0)

            # A6 without equiv -> wrong_merge_groups = 1; WITH equiv -> wrong_merge_groups = 0
            self.assertEqual(rep_no_eq["metrics"]["A6"]["wrong_merge_groups"], 1)
            self.assertEqual(rep_with_eq["metrics"]["A6"]["wrong_merge_groups"], 0)
            # A7 without equiv: series has 10 items -> C(10,2)=45 pairs (+ 55 brand = 100);
            # WITH equiv: series has 11 items -> C(11,2)=55 pairs (+ 55 brand = 110)
            self.assertEqual(rep_no_eq["metrics"]["A7"]["per_attribute"]["series"]["total_pairs"], 45)
            self.assertEqual(rep_no_eq["metrics"]["A7"]["total_synonym_pairs"], 100)
            self.assertEqual(rep_with_eq["metrics"]["A7"]["per_attribute"]["series"]["total_pairs"], 55)
            self.assertEqual(rep_with_eq["metrics"]["A7"]["total_synonym_pairs"], 110)
            self.assertEqual(rep_with_eq["metrics"]["A7"]["split_pairs"], 0)

            # Also verify two separate physical groups are NOT merged by equivalence in A7!
            preds_split = deepcopy(preds)
            split_row = deepcopy(pred_rows[-1])
            split_row["groups"]["series"] = "g_series_alpha_other"
            preds_split[f"rec_{11:08x}"] = _make_pred_map([split_row], lex)[f"rec_{11:08x}"]
            _, a7_split = score_a6_a7(gold, preds_split, lex, equivalence=eq)
            self.assertEqual(a7_split["per_attribute"]["series"]["total_pairs"], 55)
            self.assertEqual(a7_split["per_attribute"]["series"]["split_pairs"], 10)
            self.assertEqual(a7_split["split_pairs"], 10)

    def test_a10_brand_scoped_alias_pointing_to_shared_style_group(self) -> None:
        # Pure helper rule verification
        self.assertTrue(is_legal_alias_group_scope("bag_style", "brand:brand_alpha", ""))
        self.assertTrue(is_legal_alias_group_scope("shoe_style", "brand_beta", ""))
        self.assertFalse(is_legal_alias_group_scope("series", "brand:brand_alpha", ""))
        self.assertFalse(is_legal_alias_group_scope("series", "brand:brand_alpha", "brand:brand_beta"))
        self.assertFalse(is_legal_alias_group_scope("bag_style", "", "brand:brand_alpha"))
        self.assertFalse(is_legal_alias_group_scope("bag_style", "brand_alpha", "brand_alpha", group_attr_code="series"))

        with tempfile.TemporaryDirectory() as td:
            db_ok = Path(td) / "shared_style_ok.db"
            conn = sqlite3.connect(str(db_ok))
            conn.executescript(
                """
                CREATE TABLE pi_attr_groups (id TEXT PRIMARY KEY, profile_id TEXT, attr_code TEXT, scope_key TEXT, status TEXT, hit_count INTEGER);
                CREATE TABLE pi_attr_aliases (id TEXT PRIMARY KEY, profile_id TEXT, attr_code TEXT, scope_key TEXT, group_id TEXT, hit_count INTEGER);
                CREATE TABLE pi_item_observations (profile_id TEXT, item_key TEXT, attr_code TEXT, scope_key TEXT, alias_id TEXT);
                """
            )
            # Parentless shared bag_style group (scope_key='') targeted by brand-scoped aliases
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_handbag', 'p1', 'bag_style', '', 'active', 2)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a_alpha', 'p1', 'bag_style', 'brand:brand_alpha', 'g_handbag', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a_beta', 'p1', 'bag_style', 'brand:brand_beta', 'g_handbag', 1)")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'ds:rec_1', 'bag_style', 'brand:brand_alpha', 'a_alpha')")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'ds:rec_2', 'bag_style', 'brand:brand_beta', 'a_beta')")
            conn.commit()
            conn.close()

            snap_ok = export_ledger_snapshot_from_sqlite(db_ok, profile_id="p1")
            res_ok = score_a10(snap_ok)
            self.assertEqual(res_ok["status"], "pass")
            self.assertEqual(res_ok["material_conflict_groups"], 0)
            self.assertEqual(res_ok["drift_groups"], 0)

            # Negative: brand-scoped series alias pointing to parentless group MUST trigger conflict
            conn = sqlite3.connect(str(db_ok))
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_bad_ser', 'p1', 'series', '', 'active', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a_bad_ser', 'p1', 'series', 'brand:brand_alpha', 'g_bad_ser', 1)")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'ds:rec_3', 'series', 'brand:brand_alpha', 'a_bad_ser')")
            conn.commit()
            conn.close()

            snap_bad = export_ledger_snapshot_from_sqlite(db_ok, profile_id="p1")
            res_bad = score_a10(snap_bad)
            self.assertEqual(res_bad["status"], "fail")
            self.assertEqual(res_bad["material_conflict_groups"], 1)

    def _build_fixture_a12(
        self,
        *,
        total_pos: int = 20,
        wrong_pos_indices: set[int] | None = None,
        abstain_pos_indices: set[int] | None = None,
        neg_emit_indices: set[int] | None = None,
        min_pairs: int = 1,
    ) -> tuple[ConceptLexicon, dict, dict, dict, dict]:
        lex, eq_raw = _make_synthetic_bundle()
        wrong_pos_indices = wrong_pos_indices or set()
        abstain_pos_indices = abstain_pos_indices or set()
        neg_emit_indices = neg_emit_indices or set()

        groups_catalog = [
            {
                "group_id": "g_brand_alpha",
                "group_code": "GC_BR_A",
                "attr_code": "brand",
                "scope_key": "",
                "target_concept_id": "brand_alpha",
                "status": "active",
            },
            {
                "group_id": "g_brand_beta",
                "group_code": "GC_BR_B",
                "attr_code": "brand",
                "scope_key": "",
                "target_concept_id": "brand_beta",
                "status": "active",
            },
            {
                "group_id": "g_brand_gamma",
                "group_code": "GC_BR_G",
                "attr_code": "brand",
                "scope_key": "",
                "target_concept_id": "brand_gamma",
                "status": "active",
            },
            {
                "group_id": "grp_alpha_sub",
                "group_code": "GC_ALPHA_SUB",
                "attr_code": "series",
                "scope_key": "brand_alpha",
                "target_concept_id": "series_alpha_中文潜",
                "canonical_name": "潜航者",
                "status": "active",
            },
            {
                "group_id": "grp_beta_dive",
                "group_code": "GC_BETA_DIVE",
                "attr_code": "series",
                "scope_key": "brand_beta",
                "target_concept_id": "series_beta_dive",
                "canonical_name": "DeepSeaX",
                "status": "active",
            },
            {
                "group_id": "grp_pend_raw",
                "group_code": "GC_PEND_RAW",
                "attr_code": "series",
                "scope_key": "brand_gamma",
                "target_concept_id": None,
                "canonical_name": "未知别名X",
                "status": "pending",
            },
        ]

        cases = []
        memberships = []
        pred_rows = []
        for idx in range(1, total_pos + 1):
            rid = f"rec_{idx:08x}"
            is_beta = idx == 2  # Case 2 is BetaBrand with same nickname "海蛟" for comparable cross-brand pair
            brand_cid = "brand_beta" if is_beta else "brand_alpha"
            brand_name = "BetaBrand" if is_beta else "AlphaBrand"
            exp_cid = "series_beta_dive" if is_beta else "series_alpha_sub"
            right_gid = "grp_beta_dive" if is_beta else "grp_alpha_sub"
            wrong_gid = "grp_alpha_sub" if is_beta else "grp_beta_dive"

            cases.append(
                {
                    "case_id": f"c_{idx}",
                    "record_id": rid,
                    "normalized_nickname": "海蛟",
                    "target_attr": "series",
                    "polarity": "positive",
                    "brand_concept_id": brand_cid,
                    "expected_concept_id": exp_cid,
                }
            )
            if idx in abstain_pos_indices:
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"brand": brand_name, "series": "MISSING"},
                        "groups": {"brand": f"g_{brand_cid}", "series": None},
                    }
                )
            elif idx in wrong_pos_indices:
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"brand": brand_name, "series": "WRONG"},
                        "groups": {"brand": f"g_{brand_cid}", "series": wrong_gid},
                    }
                )
                memberships.append(
                    {
                        "record_id": rid,
                        "attr_code": "series",
                        "group_id": wrong_gid,
                        "normalized_surface": "海蛟",
                        "status": "active",
                    }
                )
            else:
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"brand": brand_name, "series": "DeepSeaX" if is_beta else "潜航者"},
                        "groups": {"brand": f"g_{brand_cid}", "series": right_gid},
                    }
                )
                memberships.append(
                    {
                        "record_id": rid,
                        "attr_code": "series",
                        "group_id": right_gid,
                        "normalized_surface": "海蛟",
                        "status": "active",
                    }
                )

        # Add negative controls
        for nidx in (1001,):
            rid = f"rec_{nidx:08x}"
            cases.append(
                {
                    "case_id": f"c_{nidx}",
                    "record_id": rid,
                    "normalized_nickname": "海蛟",
                    "target_attr": "series",
                    "polarity": "negative",
                    "brand_concept_id": "brand_gamma",
                    "expected_concept_id": None,
                }
            )
            if nidx in neg_emit_indices:
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"brand": "GammaBrand", "series": "潜航者"},
                        "groups": {"brand": "g_brand_gamma", "series": "grp_alpha_sub"},
                    }
                )
                memberships.append(
                    {
                        "record_id": rid,
                        "attr_code": "series",
                        "group_id": "grp_alpha_sub",
                        "normalized_surface": "海蛟",
                        "status": "active",
                    }
                )
            else:
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"brand": "GammaBrand", "series": "MISSING"},
                        "groups": {"brand": "g_brand_gamma", "series": None},
                    }
                )

        release_meta = {"release_id": "rel_test_1", "vocab_version": "3.0.8"}
        cases_raw = {
            "schema_version": "a12-cases-v1",
            "expected_release": release_meta,
            "min_comparable_pairs": min_pairs,
            "cases": cases,
            "comparable_pairs": [
                {
                    "pair_id": "pair_alpha_beta",
                    "normalized_nickname": "海蛟",
                    "target_attr": "series",
                    "case_id_a": "c_1",
                    "case_id_b": "c_2",
                }
            ],
        }
        gi_raw = {
            "schema_version": "attr-group-index-v1",
            "release": release_meta,
            "groups": groups_catalog,
            "memberships": memberships,
        }
        return lex, eq_raw, cases_raw, gi_raw, {r["record_id"]: r for r in pred_rows}

    def test_a12_threshold_boundaries_19_of_20_and_171_180_190(self) -> None:
        # 1. Exact 19/20 pass (1 abstained positive -> C=19, P=19, T=20 -> 100% prec >=95%, 95% rec >=90%)
        # AND wrong_pos case: C=19, P=20, T=20 -> 95.00% prec == 19/20 >= 95%, 95.00% rec >= 90%
        lex, eq_raw, cases_raw, gi_raw, _ = self._build_fixture_a12(total_pos=20)
        eq = parse_equivalence_table(eq_raw, lexicon=lex)
        # Swap case 20 to emit wrong group with SAME brand (so precision=19/20 without cross-brand failure)
        gi_raw["groups"].append(
            {
                "group_id": "grp_alpha_wrong_same_brand",
                "group_code": "GC_ALPHA_W",
                "attr_code": "series",
                "scope_key": "brand_alpha",
                "target_concept_id": "series_alpha_basket",
                "canonical_name": "BasketLock",
                "status": "active",
            }
        )
        # Rebuild clean preds: item 20 gets grp_alpha_wrong_same_brand
        _, _, _, _, pred_dict = self._build_fixture_a12(total_pos=20)
        rid20 = f"rec_{20:08x}"
        pred_dict[rid20]["attributes"]["series"] = "BasketLock"
        pred_dict[rid20]["groups"]["series"] = "grp_alpha_wrong_same_brand"
        gi_raw["memberships"] = [m for m in gi_raw["memberships"] if m["record_id"] != rid20]
        gi_raw["memberships"].append(
            {
                "record_id": rid20,
                "attr_code": "series",
                "group_id": "grp_alpha_wrong_same_brand",
                "normalized_surface": "海蛟",
                "status": "active",
            }
        )
        res_19_20 = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pred_dict.values()), lex),
            parse_group_index(gi_raw),
            lex,
            equivalence=eq,
        )
        self.assertEqual(res_19_20["status"], "pass")
        self.assertTrue(res_19_20["passed"])
        self.assertEqual((res_19_20["counts"]["C"], res_19_20["counts"]["P"], res_19_20["counts"]["T"]), (19, 20, 20))

        # 2. Drop below 95% by having 1 negative emit wrong same-brand group -> C=19, P=21, T=20 -> 19*100=1900 < 95*21=1995
        rid_neg = f"rec_{1001:08x}"
        pred_dict[rid_neg]["attributes"]["series"] = "BasketLock"
        pred_dict[rid_neg]["groups"]["series"] = "grp_alpha_wrong_same_brand"
        gi_raw["memberships"].append(
            {
                "record_id": rid_neg,
                "attr_code": "series",
                "group_id": "grp_alpha_wrong_same_brand",
                "normalized_surface": "海蛟",
                "status": "active",
            }
        )
        res_19_21 = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pred_dict.values()), lex),
            parse_group_index(gi_raw),
            lex,
            equivalence=eq,
        )
        self.assertEqual(res_19_21["status"], "fail")
        self.assertFalse(res_19_21["precision"]["passed"])

        # 3. Design §8.2 exact boundary C=171, P=180, T=190 -> pass; P=181 -> fail; T=191 -> fail
        lex_b, eq_b_raw, cases_b_raw, gi_b_raw, pdict_b = self._build_fixture_a12(
            total_pos=190,
            abstain_pos_indices=set(range(181, 191)),
        )
        gi_b_raw["groups"].append(
            {
                "group_id": "grp_alpha_wrong_same_brand",
                "group_code": "GC_ALPHA_W",
                "attr_code": "series",
                "scope_key": "brand_alpha",
                "target_concept_id": "series_alpha_basket",
                "status": "active",
            }
        )
        for idx in range(172, 181):  # 9 wrong positive answers -> C=171, P=180, T=190
            r = f"rec_{idx:08x}"
            pdict_b[r]["attributes"]["series"] = "BasketLock"
            pdict_b[r]["groups"]["series"] = "grp_alpha_wrong_same_brand"
            gi_b_raw["memberships"] = [m for m in gi_b_raw["memberships"] if m["record_id"] != r]
            gi_b_raw["memberships"].append(
                {
                    "record_id": r,
                    "attr_code": "series",
                    "group_id": "grp_alpha_wrong_same_brand",
                    "normalized_surface": "海蛟",
                    "status": "active",
                }
            )
        eq_b = parse_equivalence_table(eq_b_raw, lexicon=lex_b)
        res_171 = score_a12(
            parse_a12_cases(cases_b_raw, lexicon=lex_b),
            _make_pred_map(list(pdict_b.values()), lex_b),
            parse_group_index(gi_b_raw),
            lex_b,
            equivalence=eq_b,
        )
        self.assertEqual(res_171["status"], "pass")
        self.assertEqual((res_171["counts"]["C"], res_171["counts"]["P"], res_171["counts"]["T"]), (171, 180, 190))

        # P -> 181 via negative false positive -> precision fails (171/181 < 95%)
        pdict_p181 = deepcopy(pdict_b)
        gi_p181 = deepcopy(gi_b_raw)
        pdict_p181[rid_neg]["attributes"]["series"] = "BasketLock"
        pdict_p181[rid_neg]["groups"]["series"] = "grp_alpha_wrong_same_brand"
        gi_p181["memberships"].append(
            {"record_id": rid_neg, "attr_code": "series", "group_id": "grp_alpha_wrong_same_brand", "normalized_surface": "海蛟", "status": "active"}
        )
        res_p181 = score_a12(
            parse_a12_cases(cases_b_raw, lexicon=lex_b),
            _make_pred_map(list(pdict_p181.values()), lex_b),
            parse_group_index(gi_p181),
            lex_b,
            equivalence=eq_b,
        )
        self.assertEqual(res_p181["status"], "fail")
        self.assertFalse(res_p181["precision"]["passed"])
        self.assertTrue(res_p181["recall"]["passed"])

        # T -> 191 via one more abstained positive -> recall fails (171/191 < 90%)
        cases_t191 = deepcopy(cases_b_raw)
        pdict_t191 = deepcopy(pdict_b)
        rid191 = f"rec_{191:08x}"
        cases_t191["cases"].append(
            {
                "case_id": "c_191",
                "record_id": rid191,
                "normalized_nickname": "海蛟",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_alpha",
                "expected_concept_id": "series_alpha_sub",
            }
        )
        pdict_t191[rid191] = {
            "record_id": rid191,
            "item_status": "ok",
            "category": "腕表",
            "attributes": {"brand": "AlphaBrand", "series": "MISSING"},
            "groups": {"brand": "g_brand_alpha", "series": None},
        }
        res_t191 = score_a12(
            parse_a12_cases(cases_t191, lexicon=lex_b),
            _make_pred_map(list(pdict_t191.values()), lex_b),
            parse_group_index(gi_b_raw),
            lex_b,
            equivalence=eq_b,
        )
        self.assertEqual(res_t191["status"], "fail")
        self.assertTrue(res_t191["precision"]["passed"])
        self.assertFalse(res_t191["recall"]["passed"])

    def test_a12_cross_brand_same_group_swapped_and_one_side_wrong(self) -> None:
        # 1. 同名同组: Alpha and Beta both get grp_alpha_sub
        lex, eq_raw, cases_raw, gi_raw, pdict = self._build_fixture_a12(total_pos=20, wrong_pos_indices={2})
        eq = parse_equivalence_table(eq_raw, lexicon=lex)
        res_same = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pdict.values()), lex),
            parse_group_index(gi_raw),
            lex,
            equivalence=eq,
        )
        self.assertEqual(res_same["status"], "fail")
        self.assertEqual(res_same["cross_brand"]["collision_pairs"], 1)

        # 2. 两组对调: c_1 (Alpha) gets grp_beta_dive, c_2 (Beta) gets grp_alpha_sub -> precision would be 18/20 anyway, test 40 cases so precision >=95% if only cross-brand mattered
        lex2, eq_raw2, cases_40, gi_40, pdict_40 = self._build_fixture_a12(total_pos=40, wrong_pos_indices={1, 2})
        res_swap = score_a12(
            parse_a12_cases(cases_40, lexicon=lex2),
            _make_pred_map(list(pdict_40.values()), lex2),
            parse_group_index(gi_40),
            lex2,
            equivalence=parse_equivalence_table(eq_raw2, lexicon=lex2),
        )
        self.assertEqual(res_swap["status"], "fail")
        self.assertEqual(res_swap["cross_brand"]["collision_pairs"], 0)
        self.assertEqual(res_swap["cross_brand"]["cross_brand_misassigned_slots"], 2)

        # 3. 只错一方: c_1 (Alpha) abstains, c_2 (Beta) wrongly gets grp_alpha_sub -> misassigned == 1 -> FAIL
        lex3, eq_raw3, cases_40b, gi_40b, pdict_40b = self._build_fixture_a12(
            total_pos=40, abstain_pos_indices={1}, wrong_pos_indices={2}
        )
        res_one_wrong = score_a12(
            parse_a12_cases(cases_40b, lexicon=lex3),
            _make_pred_map(list(pdict_40b.values()), lex3),
            parse_group_index(gi_40b),
            lex3,
            equivalence=parse_equivalence_table(eq_raw3, lexicon=lex3),
        )
        self.assertEqual(res_one_wrong["status"], "fail")
        self.assertEqual(res_one_wrong["cross_brand"]["cross_brand_misassigned_slots"], 1)

    def test_a12_shared_style_different_series_dual_slot(self) -> None:
        lex, eq_raw = _make_synthetic_bundle()
        eq = parse_equivalence_table(eq_raw, lexicon=lex)
        groups_catalog = [
            {
                "group_id": "gb_a",
                "group_code": "GC_BR_A",
                "attr_code": "brand",
                "scope_key": "",
                "target_concept_id": "brand_alpha",
                "status": "active",
            },
            {
                "group_id": "gb_b",
                "group_code": "GC_BR_B",
                "attr_code": "brand",
                "scope_key": "",
                "target_concept_id": "brand_beta",
                "status": "active",
            },
            {
                "group_id": "grp_style_handbag",
                "group_code": "GC_HANDBAG",
                "attr_code": "bag_style",
                "scope_key": "",  # parentless shared style group
                "target_concept_id": "bag_style_handbag",
                "status": "active",
            },
            {
                "group_id": "grp_alpha_basket",
                "group_code": "GC_ALPHA_BSK",
                "attr_code": "series",
                "scope_key": "brand_alpha",
                "target_concept_id": "series_alpha_basket",
                "status": "active",
            },
            {
                "group_id": "grp_beta_toni",
                "group_code": "GC_BETA_TONI",
                "attr_code": "series",
                "scope_key": "brand_beta",
                "target_concept_id": "series_beta_tote",
                "status": "active",
            },
        ]
        # Build 2 items (Alpha & Beta "菜篮子") -> 4 scored slots (2 bag_style sharing grp_style_handbag + 2 separate series)
        cases = [
            {
                "case_id": "a_style",
                "record_id": "rec_0000a001",
                "normalized_nickname": "菜篮子",
                "target_attr": "bag_style",
                "polarity": "positive",
                "brand_concept_id": "brand_alpha",
                "expected_concept_id": "bag_style_handbag",
                "expected_scope_key": "",
            },
            {
                "case_id": "a_series",
                "record_id": "rec_0000a001",
                "normalized_nickname": "菜篮子",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_alpha",
                "expected_concept_id": "series_alpha_basket",
            },
            {
                "case_id": "b_style",
                "record_id": "rec_0000b001",
                "normalized_nickname": "菜篮子",
                "target_attr": "bag_style",
                "polarity": "positive",
                "brand_concept_id": "brand_beta",
                "expected_concept_id": "bag_style_handbag",
                "expected_scope_key": "",
            },
            {
                "case_id": "b_series",
                "record_id": "rec_0000b001",
                "normalized_nickname": "菜篮子",
                "target_attr": "series",
                "polarity": "positive",
                "brand_concept_id": "brand_beta",
                "expected_concept_id": "series_beta_tote",
            },
        ]
        memberships = [
            {"record_id": "rec_0000a001", "attr_code": "bag_style", "group_id": "grp_style_handbag", "status": "active"},
            {"record_id": "rec_0000a001", "attr_code": "series", "group_id": "grp_alpha_basket", "status": "active"},
            {"record_id": "rec_0000b001", "attr_code": "bag_style", "group_id": "grp_style_handbag", "status": "active"},
            {"record_id": "rec_0000b001", "attr_code": "series", "group_id": "grp_beta_toni", "status": "active"},
        ]
        preds_list = [
            {
                "record_id": "rec_0000a001",
                "item_status": "ok",
                "category": "箱包",
                "attributes": {"brand": "AlphaBrand", "bag_style": "手提包", "series": "BasketLock"},
                "groups": {"brand": "gb_a", "bag_style": "grp_style_handbag", "series": "grp_alpha_basket"},
            },
            {
                "record_id": "rec_0000b001",
                "item_status": "ok",
                "category": "箱包",
                "attributes": {"brand": "BetaBrand", "bag_style": "手提包", "series": "ToniBucket"},
                "groups": {"brand": "gb_b", "bag_style": "grp_style_handbag", "series": "grp_beta_toni"},
            },
        ]
        cases_suite = parse_a12_cases(
            {
                "min_comparable_pairs": 1,
                "cases": cases,
                "comparable_pairs": [
                    {
                        "pair_id": "pair_basket_series",
                        "normalized_nickname": "菜篮子",
                        "target_attr": "series",
                        "case_id_a": "a_series",
                        "case_id_b": "b_series",
                    }
                ],
            },
            lexicon=lex,
        )
        gi = parse_group_index({"release": {"release_id": "r1"}, "groups": groups_catalog, "memberships": memberships})
        res = score_a12(cases_suite, _make_pred_map(preds_list, lex), gi, lex, equivalence=eq)
        self.assertEqual(res["status"], "pass")
        self.assertEqual((res["counts"]["C"], res["counts"]["P"], res["counts"]["T"]), (4, 4, 4))
        self.assertEqual(res["cross_brand"]["collision_pairs"], 0)
        self.assertEqual(res["breakdowns"]["by_attribute"]["bag_style"]["C"], 2)
        self.assertEqual(res["breakdowns"]["by_attribute"]["series"]["C"], 2)

    def test_a12_missing_brand_all_abstain_and_speculative_minimal_rules(self) -> None:
        # 1. Missing brand cases:
        # (a) Brandless negative item wrongly outputs brand-scoped series group -> negative_false_group_count=1, P+=1 -> fails precision
        lex, eq_raw, cases_raw, gi_raw, pdict = self._build_fixture_a12(total_pos=2)
        cases_raw["cases"].append(
            {
                "case_id": "c_no_brand_neg",
                "record_id": "rec_00009001",
                "normalized_nickname": "海蛟",
                "target_attr": "series",
                "polarity": "negative",
                "brand_concept_id": None,
                "expected_concept_id": None,
            }
        )
        pdict["rec_00009001"] = {
            "record_id": "rec_00009001",
            "item_status": "ok",
            "category": "腕表",
            "attributes": {"brand": "MISSING", "series": "潜航者"},
            "groups": {"brand": None, "series": "grp_alpha_sub"},
        }
        gi_raw["memberships"].append(
            {"record_id": "rec_00009001", "attr_code": "series", "group_id": "grp_alpha_sub", "status": "active"}
        )
        res_mb_neg = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pdict.values()), lex),
            parse_group_index(gi_raw),
            lex,
            equivalence=parse_equivalence_table(eq_raw, lexicon=lex),
        )
        self.assertEqual(res_mb_neg["status"], "fail")
        self.assertEqual(res_mb_neg["counts"]["negative_false_group_count"], 1)

        # (b) Positive series slot linked to group with MISSING scope_key='' -> fails semantic parent scope -> C drops
        lex_s, eq_s, cases_s, gi_s, pdict_s = self._build_fixture_a12(total_pos=2)
        next(g for g in gi_s["groups"] if g["group_id"] == "grp_alpha_sub")["scope_key"] = ""  # invalid empty scope on series group
        res_mb_grp = score_a12(
            parse_a12_cases(cases_s, lexicon=lex_s),
            _make_pred_map(list(pdict_s.values()), lex_s),
            parse_group_index(gi_s),
            lex_s,
            equivalence=parse_equivalence_table(eq_s, lexicon=lex_s),
        )
        self.assertEqual(res_mb_grp["status"], "fail")
        self.assertEqual(res_mb_grp["counts"]["C"], 1)  # only BetaBrand passed; AlphaBrand failed parent domain

        # 2. All abstain (全部弃权) -> MUST NOT pass (status == 'fail', passed == False)
        lex_a, eq_a, cases_a, gi_a, pdict_a = self._build_fixture_a12(
            total_pos=10, abstain_pos_indices=set(range(1, 11))
        )
        res_abstain = score_a12(
            parse_a12_cases(cases_a, lexicon=lex_a),
            _make_pred_map(list(pdict_a.values()), lex_a),
            parse_group_index(gi_a),
            lex_a,
            equivalence=parse_equivalence_table(eq_a, lexicon=lex_a),
        )
        self.assertEqual(res_abstain["status"], "fail")
        self.assertFalse(res_abstain["passed"])
        self.assertEqual((res_abstain["counts"]["C"], res_abstain["counts"]["P"], res_abstain["counts"]["T"]), (0, 0, 10))

        # 3. Speculative minimal-rule high-abstain (100 positives, 2 answered right -> 100% prec, 2% recall -> FAIL)
        lex_sp, eq_sp, cases_sp, gi_sp, pdict_sp = self._build_fixture_a12(
            total_pos=100, abstain_pos_indices=set(range(3, 101))
        )
        res_spec = score_a12(
            parse_a12_cases(cases_sp, lexicon=lex_sp),
            _make_pred_map(list(pdict_sp.values()), lex_sp),
            parse_group_index(gi_sp),
            lex_sp,
            equivalence=parse_equivalence_table(eq_sp, lexicon=lex_sp),
        )
        self.assertEqual(res_spec["status"], "fail")
        self.assertTrue(res_spec["precision"]["passed"])
        self.assertFalse(res_spec["recall"]["passed"])
        self.assertEqual((res_spec["counts"]["C"], res_spec["counts"]["P"], res_spec["counts"]["T"]), (2, 2, 100))

    def test_a12_material_checks_unverifiable_pending_and_cli_e2e(self) -> None:
        lex, eq_raw, cases_raw, gi_raw, pdict = self._build_fixture_a12(total_pos=4, min_pairs=2)
        eq = parse_equivalence_table(eq_raw, lexicon=lex)

        # 1. Insufficient comparable pairs (1 emitted < min 2, 0 collisions, 100% prec/rec) -> unverifiable
        res_unv = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pdict.values()), lex),
            parse_group_index(gi_raw),
            lex,
            equivalence=eq,
        )
        self.assertEqual(res_unv["status"], "unverifiable")
        self.assertIsNone(res_unv["passed"])

        # Fix min_pairs to 1 so baseline passes, then inject every material defect
        cases_raw["min_comparable_pairs"] = 1

        # 2a. Pending group correctly withheld (MISSING) vs wrongly emitted as business group
        pdict_pend_ok = deepcopy(pdict)
        gi_pend_ok = deepcopy(gi_raw)
        rid3 = f"rec_{3:08x}"
        pdict_pend_ok[rid3]["attributes"]["series"] = "MISSING"
        pdict_pend_ok[rid3]["groups"]["series"] = None
        gi_pend_ok["memberships"] = [m for m in gi_pend_ok["memberships"] if m["record_id"] != rid3]
        gi_pend_ok["memberships"].append(
            {"record_id": rid3, "attr_code": "series", "group_id": "grp_pend_raw", "normalized_surface": "海蛟", "status": "pending"}
        )
        res_pend_ok = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pdict_pend_ok.values()), lex),
            parse_group_index(gi_pend_ok),
            lex,
            equivalence=eq,
        )
        # C=3, P=3, T=4 -> recall 75% (fails recall), crucially material_valid IS True and pending_only_count=1
        self.assertTrue(res_pend_ok["material_valid"])
        self.assertEqual(res_pend_ok["counts"]["pending_only_count"], 1)

        pdict_pend_emit = deepcopy(pdict)
        gi_pend_emit = deepcopy(gi_raw)
        pdict_pend_emit[rid3]["attributes"]["series"] = "未知别名X"
        pdict_pend_emit[rid3]["groups"]["series"] = "grp_pend_raw"
        gi_pend_emit["memberships"] = [m for m in gi_pend_emit["memberships"] if m["record_id"] != rid3]
        gi_pend_emit["memberships"].append(
            {"record_id": rid3, "attr_code": "series", "group_id": "grp_pend_raw", "normalized_surface": "海蛟", "status": "pending"}
        )
        res_pend_emit = score_a12(
            parse_a12_cases(cases_raw, lexicon=lex),
            _make_pred_map(list(pdict_pend_emit.values()), lex),
            parse_group_index(gi_pend_emit),
            lex,
            equivalence=eq,
        )
        self.assertTrue(res_pend_emit["material_valid"])
        self.assertEqual(res_pend_emit["counts"]["pending_emitted_as_business_count"], 1)
        self.assertEqual(res_pend_emit["counts"]["P"], 4)
        self.assertEqual(res_pend_emit["counts"]["C"], 3)

        # 2b. Material errors:
        # - Missing prediction row
        pdict_miss = deepcopy(pdict)
        pdict_miss.pop(f"rec_{4:08x}")
        res_m1 = score_a12(parse_a12_cases(cases_raw, lexicon=lex), _make_pred_map(list(pdict_miss.values()), lex), parse_group_index(gi_raw), lex, equivalence=eq)
        self.assertFalse(res_m1["material_valid"])
        self.assertEqual(res_m1["material_errors"][0]["code"], "missing_prediction_row")

        # - Duplicate case
        cases_dup = deepcopy(cases_raw)
        cases_dup["cases"].append(cases_dup["cases"][0])
        res_m2 = score_a12(parse_a12_cases(cases_dup, lexicon=lex), _make_pred_map(list(pdict.values()), lex), parse_group_index(gi_raw), lex, equivalence=eq)
        self.assertFalse(res_m2["material_valid"])
        self.assertEqual(res_m2["material_errors"][0]["code"], "duplicate_case")

        # - Incomplete catalog (missing scope_key)
        gi_inc = deepcopy(gi_raw)
        del gi_inc["groups"][0]["scope_key"]
        res_m3 = score_a12(parse_a12_cases(cases_raw, lexicon=lex), _make_pred_map(list(pdict.values()), lex), parse_group_index(gi_inc), lex, equivalence=eq)
        self.assertFalse(res_m3["material_valid"])
        self.assertEqual(res_m3["material_errors"][0]["code"], "incomplete_catalog")

        # - Dangling groupId in prediction / membership
        pdict_dang = deepcopy(pdict)
        pdict_dang[f"rec_{1:08x}"]["groups"]["series"] = "grp_nonexistent"
        res_m4 = score_a12(parse_a12_cases(cases_raw, lexicon=lex), _make_pred_map(list(pdict_dang.values()), lex), parse_group_index(gi_raw), lex, equivalence=eq)
        self.assertFalse(res_m4["material_valid"])
        self.assertEqual(res_m4["material_errors"][0]["code"], "dangling_group_id")

        # - Pred vs actual mismatch (hidden active business group in prediction while active in memberships)
        pdict_hid = deepcopy(pdict)
        pdict_hid[rid3]["attributes"]["series"] = "MISSING"
        pdict_hid[rid3]["groups"]["series"] = None
        res_m5 = score_a12(parse_a12_cases(cases_raw, lexicon=lex), _make_pred_map(list(pdict_hid.values()), lex), parse_group_index(gi_raw), lex, equivalence=eq)
        self.assertFalse(res_m5["material_valid"])
        self.assertEqual(res_m5["material_errors"][0]["code"], "hidden_actual_group")

        # - Release digest mismatch
        gi_rel = deepcopy(gi_raw)
        gi_rel["release"]["release_id"] = "wrong_release"
        res_m6 = score_a12(parse_a12_cases(cases_raw, lexicon=lex), _make_pred_map(list(pdict.values()), lex), parse_group_index(gi_rel), lex, equivalence=eq)
        self.assertFalse(res_m6["material_valid"])
        self.assertEqual(res_m6["material_errors"][0]["code"], "release_mismatch")

        # 3. CLI end-to-end run with --equivalence, --a12-cases, --group-index
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lex_p = td_p / "concepts.json"
            lex_p.write_text(json.dumps(_make_synthetic_bundle_payload(), ensure_ascii=False), encoding="utf-8")

            eq_p = td_p / "equiv.json"
            eq_p.write_text(json.dumps(eq_raw, ensure_ascii=False), encoding="utf-8")
            cases_p = td_p / "a12_cases.json"
            cases_p.write_text(json.dumps(cases_raw, ensure_ascii=False), encoding="utf-8")
            gi_p = td_p / "group_index.json"
            gi_p.write_text(json.dumps(gi_raw, ensure_ascii=False), encoding="utf-8")
            preds_p = td_p / "a12_preds.jsonl"
            preds_p.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in pdict.values()) + "\n", encoding="utf-8"
            )
            out_json = td_p / "out.json"
            out_md = td_p / "out.md"

            rc = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(lex_p),
                    "--equivalence",
                    str(eq_p),
                    "--a12-cases",
                    str(cases_p),
                    "--predictions",
                    str(preds_p),
                    "--group-index",
                    str(gi_p),
                    "--out-json",
                    str(out_json),
                    "--out-md",
                    str(out_md),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["overall_status"], "pass")
            self.assertEqual(rep["metrics"]["A12"]["status"], "pass")
            self.assertIn("| A12 |", out_md.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
