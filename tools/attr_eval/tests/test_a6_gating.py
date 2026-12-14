"""Synthetic-fixture unit tests for A6 grouping-only gating, scalar collapse, --a6-baseline diffing, and v3.0.9 loading."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from tools.attr_eval.cli import main as cli_main
from tools.attr_eval.lexicon import (
    ConceptLexicon,
    compute_lexicon_content_sha256,
    load_equivalence_table,
    load_lexicon,
)
from tools.attr_eval.normalize import NORMALIZATION_VERSION
from tools.attr_eval.schema import (
    A12CaseSlot,
    A12CaseSuite,
    A12ComparablePairSpec,
    GoldRecord,
    GoldSlot,
    GroupIndex,
    GroupIndexEntry,
    GroupMembershipEntry,
    PredictionRecord,
    load_predictions_jsonl,
)
from tools.attr_eval.score import evaluate_suite, render_markdown_report, score_a6_a7

REPO_ROOT = Path(__file__).resolve().parents[3]
V309_DIR = REPO_ROOT / "docs" / "attr-vocab" / "v3.0.9"


def _make_synthetic_lexicon() -> tuple[ConceptLexicon, dict]:
    concepts = [
        {"concept_id": "cat_watch", "canonical_label": "腕表", "attributes": ["category"], "categories": ["腕表"]},
        {"concept_id": "cat_bag", "canonical_label": "箱包", "attributes": ["category"], "categories": ["箱包"]},
        {"concept_id": "brand_alpha", "canonical_label": "AlphaCo", "attributes": ["brand"], "categories": ["腕表", "箱包"]},
        {"concept_id": "brand_beta", "canonical_label": "BetaCo", "attributes": ["brand"], "categories": ["腕表", "箱包"]},
        {"concept_id": "color_black", "canonical_label": "黑色", "attributes": ["color"], "categories": ["箱包"]},
        {"concept_id": "color_white", "canonical_label": "白色", "attributes": ["color"], "categories": ["箱包"]},
        {"concept_id": "color_blue", "canonical_label": "蓝色", "attributes": ["color"], "categories": ["箱包"]},
        {"concept_id": "bag_style_tote", "canonical_label": "托特包", "attributes": ["bag_style"], "categories": ["箱包"]},
        {"concept_id": "bag_style_handbag", "canonical_label": "手提包", "attributes": ["bag_style"], "categories": ["箱包"]},
        {"concept_id": "func_date", "canonical_label": "日期显示", "attributes": ["functions"], "categories": ["腕表"]},
        {"concept_id": "func_chrono", "canonical_label": "计时", "attributes": ["functions"], "categories": ["腕表"]},
        {
            "concept_id": "series_alpha_aurora",
            "canonical_label": "Aurora",
            "attributes": ["series"],
            "categories": ["箱包"],
            "brand_concept_id": "brand_alpha",
        },
        {
            "concept_id": "series_beta_nova",
            "canonical_label": "Nova",
            "attributes": ["series"],
            "categories": ["箱包"],
            "brand_concept_id": "brand_beta",
        },
    ]
    expressions = [
        {"surface": "极光", "concept_id": "series_alpha_aurora", "brand_concept_id": "brand_alpha"},
        {"surface": "极光", "concept_id": "series_beta_nova", "brand_concept_id": "brand_beta"},
    ]
    payload = {
        "schema_version": "attr-lexicon-v3",
        "lexicon_version": "3.0.9",
        "normalization_version": NORMALIZATION_VERSION,
        "concepts": concepts,
        "expressions": expressions,
    }
    payload["content_sha256"] = compute_lexicon_content_sha256(payload)
    return ConceptLexicon(payload, verify_sha256=True), payload


def _gold_bag(rid: str, color_cid: str, style_cid: str = "bag_style_tote", brand_cid: str = "brand_alpha", series_cid: str = "series_alpha_aurora") -> GoldRecord:
    return GoldRecord(
        record_id=rid,
        role="positive",
        stratum="bag",
        category_concept_id="cat_bag",
        attributes={
            "brand": GoldSlot("value", concept_id=brand_cid, evidence_type="text"),
            "series": GoldSlot("value", concept_id=series_cid, evidence_type="text"),
            "color": GoldSlot("value", concept_id=color_cid, evidence_type="image"),
            "bag_style": GoldSlot("value", concept_id=style_cid, evidence_type="text"),
        },
    )


def _pred_bag(rid: str, color: str, color_gid: str, style: str = "托特包", style_gid: str = "g_tote", brand: str = "AlphaCo", series: str = "Aurora", series_gid: str = "g_aurora") -> PredictionRecord:
    return PredictionRecord(
        record_id=rid,
        item_status="ok",
        category="箱包",
        attributes={"brand": brand, "series": series, "color": color, "bag_style": style},
        groups={"brand": f"g_{brand}", "series": series_gid, "color": color_gid, "bag_style": style_gid},
    )


class TestA6Gating(unittest.TestCase):
    def setUp(self) -> None:
        self.lex, self.lex_payload = _make_synthetic_lexicon()

    def test_spillover_only_passes_without_baseline(self) -> None:
        gold = [
            _gold_bag("r1", "color_black"),
            _gold_bag("r2", "color_white"),
        ]
        # Upstream extraction predicted "黑色" for BOTH records and grouped both into g_black
        preds = {
            "r1": _pred_bag("r1", "黑色", "g_black"),
            "r2": _pred_bag("r2", "黑色", "g_black"),
        }
        rep = evaluate_suite(lexicon=self.lex, gold_records=gold, predictions=preds)
        a6 = rep["metrics"]["A6"]
        self.assertTrue(a6["passed"])
        self.assertEqual(a6["status"], "pass")
        self.assertEqual(a6["wrong_merge_groups"], 1)
        self.assertEqual(a6["gated_wrong_merge_groups"], 0)
        self.assertEqual(a6["upstream_spillover_groups"], 1)
        self.assertEqual(a6["release_introduced_groups"], 0)
        self.assertFalse(a6["baseline_compared"])
        self.assertIn("no --a6-baseline", a6["gate_basis"])
        self.assertEqual(a6["wrong_merge_details"][0]["record_ids"], ["r1", "r2"])
        self.assertEqual(a6["wrong_merge_details"][0]["attribution"], "upstream_extraction_misprediction_spillover")
        self.assertFalse(a6["wrong_merge_details"][0]["is_gated"])
        self.assertFalse(a6["wrong_merge_details"][0]["has_scalar_collapse"])

        md = render_markdown_report(rep)
        self.assertIn("gated=0", md)
        self.assertIn("spillover=1", md)
        self.assertIn("baseline_compared=no", md)

    def test_true_grouping_wrong_merge_fails(self) -> None:
        gold = [
            _gold_bag("r1", "color_black"),
            _gold_bag("r2", "color_white"),
        ]
        # Extraction is right ("黑色" vs "白色"), but grouper merged both into g_bad
        preds = {
            "r1": _pred_bag("r1", "黑色", "g_bad"),
            "r2": _pred_bag("r2", "白色", "g_bad"),
        }
        a6, _ = score_a6_a7(gold, preds, self.lex)
        self.assertFalse(a6["passed"])
        self.assertEqual(a6["status"], "fail")
        self.assertEqual(a6["wrong_merge_groups"], 1)
        self.assertEqual(a6["gated_wrong_merge_groups"], 1)
        self.assertEqual(a6["upstream_spillover_groups"], 0)
        self.assertEqual(a6["release_introduced_groups"], 0)
        self.assertEqual(a6["diagnostics"]["true_grouping_wrong_merges"], 1)
        self.assertEqual(a6["wrong_merge_details"][0]["attribution"], "true_grouping_wrong_merge")
        self.assertTrue(a6["wrong_merge_details"][0]["is_gated"])
        self.assertEqual(a6["wrong_merge_details"][0]["record_ids"], ["r1", "r2"])

    def test_scalar_collapse_multivalue_fails_even_with_one_or_zero_pred_concepts(self) -> None:
        gold = [
            GoldRecord(
                record_id="w1",
                role="positive",
                stratum="watch",
                category_concept_id="cat_watch",
                attributes={
                    "functions": GoldSlot("value", concept_ids=("func_date", "func_chrono"), evidence_type="text"),
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            # Case A: only 1 lexicon concept predicted, collapsed to a scalar group_id string
            p1 = Path(td) / "pred_one.jsonl"
            p1.write_text(
                json.dumps(
                    {
                        "record_id": "w1",
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"functions": ["日期显示"]},
                        "groups": {"functions": "g_scalar_mv"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            preds_one = load_predictions_jsonl(p1, lexicon=self.lex)
            a6_one, _ = score_a6_a7(gold, preds_one, self.lex)
            self.assertFalse(a6_one["passed"])
            self.assertEqual(a6_one["status"], "fail")
            self.assertEqual(a6_one["gated_wrong_merge_groups"], 1)
            self.assertEqual(a6_one["upstream_spillover_groups"], 0)
            self.assertEqual(a6_one["diagnostics"]["scalar_collapse_wrong_merges"], 1)
            self.assertEqual(a6_one["wrong_merge_details"][0]["attribution"], "true_grouping_wrong_merge")
            self.assertTrue(a6_one["wrong_merge_details"][0]["has_scalar_collapse"])
            self.assertTrue(a6_one["wrong_merge_details"][0]["is_gated"])
            self.assertEqual(a6_one["wrong_merge_details"][0]["record_ids"], ["w1"])

            # Case B: only OOV element predicted (len(pred_cs) == 0), still collapsed -> must fail!
            p0 = Path(td) / "pred_oov.jsonl"
            p0.write_text(
                json.dumps(
                    {
                        "record_id": "w1",
                        "item_status": "ok",
                        "category": "腕表",
                        "attributes": {"functions": ["未知虚构功能"]},
                        "groups": {"functions": "g_scalar_mv"},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            preds_oov = load_predictions_jsonl(p0, lexicon=self.lex)
            a6_oov, _ = score_a6_a7(gold, preds_oov, self.lex)
            self.assertFalse(a6_oov["passed"])
            self.assertEqual(a6_oov["gated_wrong_merge_groups"], 1)
            self.assertEqual(a6_oov["upstream_spillover_groups"], 0)
            self.assertEqual(a6_oov["wrong_merge_details"][0]["predicted_concepts"], [])
            self.assertTrue(a6_oov["wrong_merge_details"][0]["has_scalar_collapse"])

            # Case C: scalar collapse on a record with only 1 gold concept -> NOT a >=2-concept wrong merge
            gold_single = [
                GoldRecord(
                    record_id="w1",
                    role="positive",
                    stratum="watch",
                    category_concept_id="cat_watch",
                    attributes={
                        "functions": GoldSlot("value", concept_ids=("func_date",), evidence_type="text"),
                    },
                ),
            ]
            a6_single, _ = score_a6_a7(gold_single, preds_one, self.lex)
            self.assertTrue(a6_single["passed"])
            self.assertEqual(a6_single["wrong_merge_groups"], 0)

    def test_baseline_diff_new_vs_existing_spillover(self) -> None:
        gold = [
            _gold_bag("r1", "color_black"),
            _gold_bag("r2", "color_white"),
        ]
        preds = {
            "r1": _pred_bag("r1", "黑色", "g_cand_black"),
            "r2": _pred_bag("r2", "黑色", "g_cand_black"),
        }

        # Existing spillover in baseline (different group_id and unsorted record_ids order) -> PASS
        base_same = evaluate_suite(
            lexicon=self.lex,
            gold_records=gold,
            predictions={
                "r1": _pred_bag("r1", "黑色", "g_base_1"),
                "r2": _pred_bag("r2", "黑色", "g_base_1"),
            },
        )
        base_same["metrics"]["A6"]["wrong_merge_details"][0]["record_ids"] = ["r2", "r1"]
        a6_pass, _ = score_a6_a7(gold, preds, self.lex, a6_baseline=base_same)
        self.assertTrue(a6_pass["passed"])
        self.assertEqual(a6_pass["status"], "pass")
        self.assertEqual(a6_pass["wrong_merge_groups"], 1)
        self.assertEqual(a6_pass["gated_wrong_merge_groups"], 0)
        self.assertEqual(a6_pass["upstream_spillover_groups"], 1)
        self.assertEqual(a6_pass["release_introduced_groups"], 0)
        self.assertTrue(a6_pass["baseline_compared"])

        # Empty baseline -> NEW spillover -> release_introduced -> FAIL
        base_empty = {"metrics": {"A6": {"wrong_merge_details": []}}}
        a6_new_empty, _ = score_a6_a7(gold, preds, self.lex, a6_baseline=base_empty)
        self.assertFalse(a6_new_empty["passed"])
        self.assertEqual(a6_new_empty["status"], "fail")
        self.assertEqual(a6_new_empty["wrong_merge_groups"], 1)
        self.assertEqual(a6_new_empty["gated_wrong_merge_groups"], 1)
        self.assertEqual(a6_new_empty["upstream_spillover_groups"], 0)
        self.assertEqual(a6_new_empty["release_introduced_groups"], 1)
        self.assertEqual(a6_new_empty["wrong_merge_details"][0]["attribution"], "release_introduced")
        self.assertTrue(a6_new_empty["wrong_merge_details"][0]["is_gated"])

        # Baseline with mismatched record_ids -> FAIL
        base_diff_rids = {
            "metrics": {
                "A6": {
                    "wrong_merge_details": [
                        {
                            "attr_code": "color",
                            "record_ids": ["r1", "r99"],
                            "true_concepts": ["color_black", "color_white"],
                        }
                    ]
                }
            }
        }
        a6_diff_rids, _ = score_a6_a7(gold, preds, self.lex, a6_baseline=base_diff_rids)
        self.assertFalse(a6_diff_rids["passed"])
        self.assertEqual(a6_diff_rids["release_introduced_groups"], 1)

        # Baseline with mismatched true_concepts -> FAIL
        base_diff_concepts = {
            "metrics": {
                "A6": {
                    "wrong_merge_details": [
                        {
                            "attr_code": "color",
                            "record_ids": ["r1", "r2"],
                            "true_concepts": ["color_black", "color_blue"],
                        }
                    ]
                }
            }
        }
        a6_diff_c, _ = score_a6_a7(gold, preds, self.lex, a6_baseline=base_diff_concepts)
        self.assertFalse(a6_diff_c["passed"])
        self.assertEqual(a6_diff_c["release_introduced_groups"], 1)

        # Baseline with mismatched attr_code -> FAIL
        base_diff_attr = {
            "metrics": {
                "A6": {
                    "wrong_merge_details": [
                        {
                            "attr_code": "bag_style",
                            "record_ids": ["r1", "r2"],
                            "true_concepts": ["color_black", "color_white"],
                        }
                    ]
                }
            }
        }
        a6_diff_a, _ = score_a6_a7(gold, preds, self.lex, a6_baseline=base_diff_attr)
        self.assertFalse(a6_diff_a["passed"])
        self.assertEqual(a6_diff_a["release_introduced_groups"], 1)

        # Legacy baseline missing record_ids -> ValueError
        base_legacy = {
            "metrics": {
                "A6": {
                    "wrong_merge_details": [
                        {"attr_code": "color", "true_concepts": ["color_black", "color_white"]}
                    ]
                }
            }
        }
        with self.assertRaises(ValueError):
            score_a6_a7(gold, preds, self.lex, a6_baseline=base_legacy)

    def test_cli_a6_baseline_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            lex_p = td_p / "lex.json"
            lex_p.write_text(json.dumps(self.lex_payload, ensure_ascii=False), encoding="utf-8")

            gold_rows = [
                {
                    "schema_version": "3.0.0",
                    "record_id": "rec_00000001",
                    "dataset_name": "lxa_market_products",
                    "is_hard_negative": False,
                    "category": {"status": "ok", "concept_id": "cat_bag", "text_evidences": [], "image_evidences": []},
                    "attributes": {
                        "brand": {"status": "ok", "concept_id": "brand_alpha", "text_evidences": [], "image_evidences": []},
                        "series": {"status": "ok", "concept_id": "series_alpha_aurora", "text_evidences": [], "image_evidences": []},
                        "color": {"status": "ok", "concept_id": "color_black", "text_evidences": [], "image_evidences": []},
                    },
                },
                {
                    "schema_version": "3.0.0",
                    "record_id": "rec_00000002",
                    "dataset_name": "lxa_market_products",
                    "is_hard_negative": False,
                    "category": {"status": "ok", "concept_id": "cat_bag", "text_evidences": [], "image_evidences": []},
                    "attributes": {
                        "brand": {"status": "ok", "concept_id": "brand_alpha", "text_evidences": [], "image_evidences": []},
                        "series": {"status": "ok", "concept_id": "series_alpha_aurora", "text_evidences": [], "image_evidences": []},
                        "color": {"status": "ok", "concept_id": "color_white", "text_evidences": [], "image_evidences": []},
                    },
                },
            ]
            gold_p = td_p / "gold.jsonl"
            gold_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in gold_rows) + "\n", encoding="utf-8")

            base_preds = [
                {
                    "record_id": "rec_00000001",
                    "item_status": "ok",
                    "category": "箱包",
                    "attributes": {"brand": "AlphaCo", "series": "Aurora", "color": "黑色"},
                    "groups": {"brand": "g_a", "series": "g_au", "color": "g_blk"},
                },
                {
                    "record_id": "rec_00000002",
                    "item_status": "ok",
                    "category": "箱包",
                    "attributes": {"brand": "AlphaCo", "series": "Aurora", "color": "黑色"},
                    "groups": {"brand": "g_a", "series": "g_au", "color": "g_blk"},
                },
            ]
            pred_base_p = td_p / "base_preds.jsonl"
            pred_base_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in base_preds) + "\n", encoding="utf-8")

            base_json = td_p / "base_report.json"
            base_md = td_p / "base_report.md"
            cli_main(
                [
                    "score",
                    "--lexicon",
                    str(lex_p),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(pred_base_p),
                    "--out-json",
                    str(base_json),
                    "--out-md",
                    str(base_md),
                ]
            )
            base_rep = json.loads(base_json.read_text(encoding="utf-8"))
            self.assertEqual(base_rep["metrics"]["A6"]["status"], "pass")
            self.assertEqual(base_rep["metrics"]["A6"]["gated_wrong_merge_groups"], 0)
            self.assertEqual(base_rep["metrics"]["A6"]["upstream_spillover_groups"], 1)
            self.assertFalse(base_rep["metrics"]["A6"]["baseline_compared"])
            self.assertIn("baseline_compared=no", base_md.read_text(encoding="utf-8"))

            # Candidate with same spillover passes A6 with --a6-baseline (overall not fail)
            cand_same_json = td_p / "cand_same.json"
            cand_same_md = td_p / "cand_same.md"
            cli_main(
                [
                    "score",
                    "--lexicon",
                    str(lex_p),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(pred_base_p),
                    "--a6-baseline",
                    str(base_json),
                    "--out-json",
                    str(cand_same_json),
                    "--out-md",
                    str(cand_same_md),
                ]
            )
            same_rep = json.loads(cand_same_json.read_text(encoding="utf-8"))
            self.assertNotEqual(same_rep["overall_status"], "fail")
            self.assertEqual(same_rep["metrics"]["A6"]["status"], "pass")
            self.assertTrue(same_rep["metrics"]["A6"]["baseline_compared"])
            self.assertIn("baseline_compared=yes", cand_same_md.read_text(encoding="utf-8"))

            # Candidate introducing a brand-new spillover against empty baseline fails (exit code 2)
            empty_base_p = td_p / "empty_base.json"
            empty_base_p.write_text(json.dumps({"metrics": {"A6": {"wrong_merge_details": []}}}), encoding="utf-8")
            cand_new_json = td_p / "cand_new.json"
            rc_new = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(lex_p),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(pred_base_p),
                    "--a6-baseline",
                    str(empty_base_p),
                    "--out-json",
                    str(cand_new_json),
                ]
            )
            self.assertEqual(rc_new, 2)
            new_rep = json.loads(cand_new_json.read_text(encoding="utf-8"))
            self.assertEqual(new_rep["overall_status"], "fail")
            self.assertEqual(new_rep["metrics"]["A6"]["status"], "fail")
            self.assertEqual(new_rep["metrics"]["A6"]["release_introduced_groups"], 1)

    def test_a2_a3_a5_a7_a12_unchanged_by_a6_baseline_mode(self) -> None:
        gold = [
            _gold_bag("r1", "color_black", style_cid="bag_style_tote", brand_cid="brand_alpha", series_cid="series_alpha_aurora"),
            _gold_bag("r2", "color_white", style_cid="bag_style_handbag", brand_cid="brand_beta", series_cid="series_beta_nova"),
        ]
        preds = {
            "r1": _pred_bag("r1", "黑色", "g_blk", style="托特包", style_gid="g_tote", brand="AlphaCo", series="极光", series_gid="g_a_au"),
            "r2": _pred_bag("r2", "黑色", "g_blk", style="手提包", style_gid="g_hb", brand="BetaCo", series="极光", series_gid="g_b_no"),
        }
        a12_cases = A12CaseSuite(
            cases=(
                A12CaseSlot(
                    case_id="c1",
                    record_id="r1",
                    normalized_nickname="极光",
                    target_attr="series",
                    polarity="positive",
                    brand_concept_id="brand_alpha",
                    expected_concept_id="series_alpha_aurora",
                    expected_scope_key="brand_alpha",
                    raw_nickname="极光",
                ),
                A12CaseSlot(
                    case_id="c2",
                    record_id="r2",
                    normalized_nickname="极光",
                    target_attr="series",
                    polarity="positive",
                    brand_concept_id="brand_beta",
                    expected_concept_id="series_beta_nova",
                    expected_scope_key="brand_beta",
                    raw_nickname="极光",
                ),
            ),
            comparable_pairs=(
                A12ComparablePairSpec(
                    pair_id="p1",
                    normalized_nickname="极光",
                    target_attr="series",
                    case_id_a="c1",
                    case_id_b="c2",
                    brand_a="brand_alpha",
                    brand_b="brand_beta",
                ),
            ),
            min_comparable_pairs=1,
        )
        group_index = GroupIndex(
            release={"release_id": "rel_syn"},
            groups=(
                GroupIndexEntry(
                    group_id="g_a_au",
                    group_code="series:brand_alpha:aurora",
                    attr_code="series",
                    scope_key="brand_alpha",
                    target_concept_id="series_alpha_aurora",
                    canonical_name="Aurora",
                    release_id="rel_syn",
                ),
                GroupIndexEntry(
                    group_id="g_b_no",
                    group_code="series:brand_beta:nova",
                    attr_code="series",
                    scope_key="brand_beta",
                    target_concept_id="series_beta_nova",
                    canonical_name="Nova",
                    release_id="rel_syn",
                ),
            ),
            memberships=(
                GroupMembershipEntry(
                    record_id="r1",
                    attr_code="series",
                    group_id="g_a_au",
                    surface="极光",
                    normalized_surface="极光",
                    scope_key="brand_alpha",
                    release_id="rel_syn",
                ),
                GroupMembershipEntry(
                    record_id="r2",
                    attr_code="series",
                    group_id="g_b_no",
                    surface="极光",
                    normalized_surface="极光",
                    scope_key="brand_beta",
                    release_id="rel_syn",
                ),
            ),
        )

        rep_no_base = evaluate_suite(
            lexicon=self.lex,
            gold_records=gold,
            predictions=preds,
            a12_cases=a12_cases,
            group_index=group_index,
        )
        rep_same_base = evaluate_suite(
            lexicon=self.lex,
            gold_records=gold,
            predictions=preds,
            a12_cases=a12_cases,
            group_index=group_index,
            a6_baseline=rep_no_base,
        )
        rep_empty_base = evaluate_suite(
            lexicon=self.lex,
            gold_records=gold,
            predictions=preds,
            a12_cases=a12_cases,
            group_index=group_index,
            a6_baseline={"metrics": {"A6": {"wrong_merge_details": []}}},
        )

        self.assertEqual(rep_no_base["metrics"]["A6"]["status"], "pass")
        self.assertEqual(rep_same_base["metrics"]["A6"]["status"], "pass")
        self.assertEqual(rep_empty_base["metrics"]["A6"]["status"], "fail")

        for metric_key in ("A2", "A3", "A5", "A7", "A12"):
            self.assertEqual(rep_no_base["metrics"][metric_key], rep_same_base["metrics"][metric_key])
            self.assertEqual(rep_no_base["metrics"][metric_key], rep_empty_base["metrics"][metric_key])

    def test_v309_lexicon_and_equivalence_load_and_r65(self) -> None:
        lex309 = load_lexicon(V309_DIR)
        eq309 = load_equivalence_table(V309_DIR / "equivalence.json", lexicon=lex309)
        self.assertEqual(lex309.lexicon_version, "3.0.9")
        self.assertTrue(lex309.manifest_verified)
        self.assertEqual(eq309.version, "3.0.9")

        # Retired concepts are gone
        for retired_id in ("series_chanel_双c", "series_gucci_双g", "series_gucci_gg", "series_prada_徽章", "series_burberry_经典格纹"):
            self.assertNotIn(retired_id, lex309.concepts)

        # Bare 菱格纹 no longer maps to COCO CRUSH; official lines stay intact
        lk_lin = lex309.lookup("series", "菱格纹", category="首饰/饰品", brand_concept_id="brand_chanel")
        self.assertFalse(lk_lin.matched)
        for kept_id in ("series_gucci_gg_marmont", "series_gucci_gg_emblem", "series_celine_block_triomphe", "series_chanel_coco_crush"):
            self.assertIn(kept_id, lex309.concepts)

        # R6.5 params schema matches contract strictly
        r65 = lex309.rule_registry["R6.5"]["params"]
        self.assertEqual(set(r65.keys()), {"logo_marks", "pattern_words", "descriptor_words"})
        self.assertIsInstance(r65["logo_marks"], list)
        self.assertIsInstance(r65["pattern_words"], list)
        self.assertIsInstance(r65["descriptor_words"], list)


if __name__ == "__main__":
    unittest.main()
