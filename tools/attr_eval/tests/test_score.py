"""Comprehensive regression & 12,800-scenario property-based test suite for attr-eval v3.

Uses ONLY Python standard library (`unittest`, `random`, `fractions`, `itertools`, `sqlite3`, `tempfile`).
Compares scorer results against independent naive counters, exact `Fraction` arithmetic, and
brute-force pair enumeration — never uses the scorer itself to generate expected answers.
"""

from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
import importlib.util
from itertools import combinations
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from typing import Any, Callable

from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    export_predictions_from_sqlite,
)
from tools.attr_eval.lexicon import (
    ConceptLexicon,
    LexiconValidationError,
    compute_lexicon_content_sha256,
    load_lexicon,
)
from tools.attr_eval.normalize import (
    clean_series_source_value,
    normalize_format,
    parse_open_value,
)
from tools.attr_eval.schema import (
    FaultInjection,
    GoldRecord,
    GoldSlot,
    LedgerGroupRecord,
    LedgerSnapshot,
    PredictionRecord,
    SchemaValidationError,
    validate_gold_record,
    validate_prediction_record,
)
from tools.attr_eval.score import (
    check_rate_gate,
    compare_float_rate,
    evaluate_suite,
    render_markdown_report,
    score_a1,
    score_a2_a3_a5,
    score_a4,
    score_a6_a7,
    score_a8_or_a9,
    score_a10,
    score_a11,
)

FIXTURE_LEXICON_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "synthetic_lexicon_v3.json"

PROPERTY_SEEDS = 64
SCENARIOS_PER_SEED = 200  # 64 * 200 = 12,800 property scenarios


def _load_fixture_lexicon() -> ConceptLexicon:
    return load_lexicon(FIXTURE_LEXICON_PATH, verify_sha256=True)


def _gold_rec(
    rid: str,
    cat_id: str,
    *,
    role: str = "positive",
    attrs: dict[str, GoldSlot] | None = None,
) -> GoldRecord:
    return GoldRecord(
        record_id=rid,
        role=role,
        stratum=cat_id,
        category_concept_id=cat_id,
        attributes=attrs or {},
        lexicon_version="3.0.0-synthetic",
    )


def _pred_rec(
    rid: str,
    cat: str | None,
    *,
    item_status: str = "ok",
    attrs: dict[str, Any] | None = None,
    groups: dict[str, Any] | None = None,
    lexicon: ConceptLexicon | None = None,
) -> PredictionRecord:
    return validate_prediction_record(
        {
            "record_id": rid,
            "item_status": item_status,
            "category": cat,
            "attributes": attrs or {},
            "groups": groups or {},
        },
        lexicon=lexicon,
    )


def _naive_a6_a7_oracle(
    scalar_members: list[tuple[str, str, str, str]],
    mv_members: list[tuple[str, str, str, str, bool]],
) -> tuple[int, int, int]:
    """Independent brute-force oracle for A6 wrong-merge count and A7 (split_pairs, total_pairs).

    scalar_members: list of (record_id, attr, true_concept, group_id)
    mv_members: list of (record_id, attr, resolved_concept, group_id, is_in_gold)
    """
    grp_concepts: dict[tuple[str, str], set[str]] = {}
    concept_obs: dict[tuple[str, str], set[tuple[str, str]]] = {}

    for rid, attr, cid, gid in scalar_members:
        grp_concepts.setdefault((attr, gid), set()).add(cid)
        concept_obs.setdefault((attr, cid), set()).add((rid, gid))

    for rid, attr, cid, gid, in_gold in mv_members:
        grp_concepts.setdefault((attr, gid), set()).add(cid)
        if in_gold:
            concept_obs.setdefault((attr, cid), set()).add((rid, gid))

    wrong_merges = sum(1 for cs in grp_concepts.values() if len(cs) >= 2)
    total_pairs = 0
    split_pairs = 0
    for members in concept_obs.values():
        mlist = sorted(members)
        for (_r1, g1), (_r2, g2) in combinations(mlist, 2):
            total_pairs += 1
            if g1 != g2:
                split_pairs += 1
    return wrong_merges, split_pairs, total_pairs


class TestAttrEvalUnitAndRegression(unittest.TestCase):
    """Deterministic unit & regression tests covering every spec/review requirement."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = _load_fixture_lexicon()

    # 1. Normalization & trademark / model_code boundaries
    def test_trademark_normalization_and_model_code_preservation(self) -> None:
        variants = [
            "Orbit™Line",
            "Orbit ™ Line",
            "OrbitTMLine",
            "Orbit ＴＭ Line",
            "Orbit\u200b™\u3000Line",
            "ORBIT tm LINE",
        ]
        normed = {normalize_format(v) for v in variants}
        self.assertEqual(normed, {"orbittmline"})

        cn_variants = ["中文™Line", "中文 TM Line", "中文TMLine", "中文 ™ Line", "中文 ＴＭ Line"]
        self.assertEqual({normalize_format(v) for v in cn_variants}, {"中文tmline"})

        # Must preserve 3ATM, HTM 100, and English word spaces
        self.assertEqual(normalize_format("3ATM Waterproof"), "3atm waterproof")
        self.assertEqual(normalize_format("HTM 100"), "htm 100")
        self.assertNotEqual(normalize_format("New Wave"), normalize_format("NewWave"))
        self.assertEqual(normalize_format("New Wave"), "new wave")

        # model_code MUST NOT swallow space-separated standalone ASCII TM segments
        self.assertEqual(normalize_format("AB 12 TM 34", attr_code="model_code"), "ab 12 tm 34")
        self.assertNotEqual(
            normalize_format("AB 12 TM 34", attr_code="model_code"),
            normalize_format("AB 12TM34", attr_code="model_code"),
        )
        # Explicit ™ in model_code still normalizes before NFKC
        self.assertEqual(normalize_format("AB 12 ™ 34", attr_code="model_code"), "ab 12tm34")
        # Trailing isolated " F" stripped in parse_open_value for model_code
        p1 = parse_open_value("model_code", "AB 12 TM 34 F")
        p2 = parse_open_value("model_code", "AB 12 TM 34")
        self.assertTrue(p1.ok and p2.ok)
        self.assertEqual(p1.canonical_key, p2.canonical_key)
        self.assertEqual(p1.canonical_value, "ab 12 tm 34")

    def test_format_normalization_never_collapses_semantics(self) -> None:
        non_equiv_pairs = [
            ("精钢", "316L精钢"),
            ("牛皮", "小牛皮"),
            ("皮革", "牛皮"),
            ("自动机械", "机械"),
            ("手动机械", "机械"),
            ("羊毛", "美利奴羊毛"),
            ("蓝宝石水晶玻璃", "防眩蓝宝石水晶玻璃"),
            ("玫瑰金", "18K玫瑰金"),
            ("银灰", "白色"),
            ("橙红", "红色"),
            ("玫瑰金", "金色"),
        ]
        for a, b in non_equiv_pairs:
            self.assertNotEqual(normalize_format(a), normalize_format(b), msg=f"Should stay distinct: {a} vs {b}")

    # 2. Lexicon validation & review risk #3 rules
    def test_lexicon_validation_rejects_conflicts_and_cycles(self) -> None:
        raw = json.loads(FIXTURE_LEXICON_PATH.read_text(encoding="utf-8"))

        # Cycle in parent_concept_id
        bad_cycle = deepcopy(raw)
        for c in bad_cycle["concepts"]:
            if c["concept_id"] == "material:leather":
                c["parent_concept_id"] = "material:calfskin"
        bad_cycle["content_sha256"] = compute_lexicon_content_sha256(bad_cycle)
        with self.assertRaises(LexiconValidationError):
            ConceptLexicon(bad_cycle)

        # Cross-coarse-group alias conflict
        bad_conflict = deepcopy(raw)
        bad_conflict["expressions"].append(
            {
                "surface": "银灰",
                "concept_id": "color:white",
                "attributes": ["color"],
                "categories": ["*"],
                "relation_type": "coarse_bucket",
                "rule_id": "BAD",
            }
        )
        bad_conflict["content_sha256"] = compute_lexicon_content_sha256(bad_conflict)
        with self.assertRaises(LexiconValidationError):
            ConceptLexicon(bad_conflict)

    def test_series_brand_scoping_and_unique_global_export(self) -> None:
        # Unique series "星云" (only brand:starshore) resolves even with brand=None!
        r_no_brand = self.lex.lookup("series", "星云系列", category="腕表", brand_concept_id=None)
        self.assertTrue(r_no_brand.matched)
        self.assertEqual(r_no_brand.concept_id, "series:starshore:xingyun")

        # Unique series with owning brand resolves
        r_own = self.lex.lookup("series", "星云", category="腕表", brand_concept_id="brand:starshore")
        self.assertTrue(r_own.matched)
        self.assertEqual(r_own.concept_id, "series:starshore:xingyun")

        # Unique series with CONFLICTING known brand fails with scope_mismatch
        r_other_brand = self.lex.lookup("series", "星云", category="腕表", brand_concept_id="brand:moonbay")
        self.assertFalse(r_other_brand.matched)
        self.assertEqual(r_other_brand.reason, "scope_mismatch")

        # Colliding series "月舟" (starshore & moonbay) requires brand scope!
        r_coll_no_brand = self.lex.lookup("series", "月舟", category="腕表", brand_concept_id=None)
        self.assertFalse(r_coll_no_brand.matched)
        self.assertEqual(r_coll_no_brand.reason, "ambiguous_brand_required")

        r_coll_s = self.lex.lookup("series", "月舟", category="腕表", brand_concept_id="brand:starshore")
        r_coll_m = self.lex.lookup("series", "月舟系列", category="腕表", brand_concept_id="brand:moonbay")
        self.assertTrue(r_coll_s.matched and r_coll_m.matched)
        self.assertEqual(r_coll_s.concept_id, "series:starshore:yuezhou")
        self.assertEqual(r_coll_m.concept_id, "series:moonbay:yuezhou")

        # Third brand without "月舟" fails with scope_mismatch
        r_coll_third = self.lex.lookup("series", "月舟", category="腕表", brand_concept_id="brand:orbitcraft")
        self.assertFalse(r_coll_third.matched)
        self.assertEqual(r_coll_third.reason, "scope_mismatch")

        # Missing engine brand prediction does NOT penalize series when gold.brand has text evidence
        gold = [
            _gold_rec(
                "s1",
                "cat:watch",
                attrs={
                    "brand": GoldSlot("value", concept_id="brand:starshore", evidence_type="text"),
                    "series": GoldSlot("value", concept_id="series:starshore:yuezhou", evidence_type="text"),
                },
            )
        ]
        preds = {
            "s1": _pred_rec("s1", "腕表", attrs={"brand": "MISSING", "series": "月舟"}, lexicon=self.lex),
        }
        a2, a3, _ = score_a2_a3_a5(gold, preds, self.lex, min_support=1)
        self.assertEqual(a2["cells"]["腕表.series"]["correct"], 1)
        self.assertEqual(a3["cells"]["腕表.series"]["correct"], 1)

    def test_clean_series_source_value_public_rule(self) -> None:
        # Strips own brand prefix once, keeps core series
        self.assertEqual(
            clean_series_source_value(
                "星岸 月舟系列", own_brand_names=["星岸", "Starshore"], category_terms=["腕表", "单肩包"]
            ),
            "月舟",
        )
        # Strips category/ prefix and -废弃 suffix
        self.assertEqual(
            clean_series_source_value("单肩包/星云-废弃", category_terms=["单肩包", "手镯"]),
            "星云",
        )
        # Preserves other brand names
        self.assertEqual(
            clean_series_source_value("月湾 星云", own_brand_names=["星岸"], category_terms=["腕表"]),
            "月湾 星云",
        )
        # Never slices mid-word ASCII letters (brand "Star" must not slice "Starlight")
        self.assertEqual(
            clean_series_source_value("Starlight", own_brand_names=["Star"]),
            "Starlight",
        )
        # Preserves protected inherent series name
        self.assertEqual(
            clean_series_source_value("星岸经典", own_brand_names=["星岸"], protected_series_names=["星岸经典"]),
            "星岸经典",
        )
        # Pure category word returns None
        self.assertIsNone(clean_series_source_value("腰带", category_terms=["腰带", "围巾"]))

    def test_hardware_color_16_classes_and_dial_craft_boundaries(self) -> None:
        # Hardware color maps to 16 color coarse concepts
        self.assertEqual(self.lex.lookup("hardware_color", "浅金色五金", category="箱包").concept_id, "color:gold")
        self.assertEqual(self.lex.lookup("hardware_color", "金扣", category="箱包").concept_id, "color:gold")
        self.assertEqual(self.lex.lookup("hardware_color", "枪灰色五金", category="箱包").concept_id, "color:grey")
        self.assertEqual(self.lex.lookup("hardware_color", "钯金色五金", category="箱包").concept_id, "color:silver")
        self.assertEqual(self.lex.lookup("hardware_color", "玫瑰金扣", category="箱包").concept_id, "color:rose_gold")

        # 银灰 -> grey (NOT white), 橙红 -> orange (NOT red), 灰黑盘 -> grey (NOT skeleton)
        self.assertEqual(self.lex.lookup("color", "银灰", category="箱包").concept_id, "color:grey")
        self.assertEqual(self.lex.lookup("color", "橙红", category="箱包").concept_id, "color:orange")
        self.assertEqual(self.lex.lookup("dial_color", "灰黑盘", category="腕表").concept_id, "color:grey")
        self.assertEqual(self.lex.lookup("dial_color", "镂空盘", category="腕表").concept_id, "dial_craft:skeleton")
        # 镂空 is NOT valid on bag color
        self.assertFalse(self.lex.lookup("color", "镂空", category="箱包").matched)

    def test_gold_rejects_legacy_synonym_fields(self) -> None:
        base = {
            "schema_version": "attr-gold-v3",
            "lexicon_version": "3.0.0-synthetic",
            "record_id": "g1",
            "role": "positive",
            "category_concept_id": "cat:watch",
            "attributes": {
                "case_material": {"status": "value", "concept_id": "material:316l_steel", "evidence_type": "text"}
            },
        }
        # Clean v3 passes
        validate_gold_record(base, lexicon=self.lex)

        for bad_rec_key in ("acceptable_categories", "item_synonyms"):
            bad = deepcopy(base)
            bad[bad_rec_key] = ["foo"]
            with self.assertRaises(SchemaValidationError):
                validate_gold_record(bad, lexicon=self.lex)

        for bad_slot_key in ("gold_value", "acceptable_values", "item_synonyms"):
            bad = deepcopy(base)
            bad["attributes"]["case_material"][bad_slot_key] = ["精钢"]
            with self.assertRaises(SchemaValidationError):
                validate_gold_record(bad, lexicon=self.lex)

        # Visual evidence on text-only attribute must be rejected
        bad_vis = deepcopy(base)
        bad_vis["attributes"]["case_material"]["evidence_type"] = "visual"
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(bad_vis, lexicon=self.lex)

    # 3. Exact A1 float tolerance & mixed hard-negative cases (Redesign Section 5)
    def test_a1_exact_2pct_and_other_no_extra_gate(self) -> None:
        # Float tolerance check: 1 - 49/50 = 0.020000000000000018 must pass <= 0.02
        self.assertTrue(compare_float_rate(1.0 - 49 / 50, "<=", 0.02))
        self.assertTrue(check_rate_gate(1, 50, "<=", 2, 100))
        self.assertFalse(check_rate_gate(2, 50, "<=", 2, 100))

        # Case 1: 100 records (50 pos + 50 HN): 1 HN misrouted to target, 1 HN answered "其他", 98 right
        # Overall = 98/100 (98% >= 98%), HN false-target = 1/50 (2% <= 2%) -> PASS!
        gold_100 = [_gold_rec(f"p{i}", "cat:watch", role="positive") for i in range(50)] + [
            _gold_rec(f"h{i}", "cat:non_target", role="hard_negative") for i in range(50)
        ]
        preds_1 = {f"p{i}": _pred_rec(f"p{i}", "腕表") for i in range(50)}
        for i in range(50):
            if i == 0:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "腕表")  # 1 false-target
            elif i == 1:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "其他")  # 1 "other"
            else:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "非主品类")

        r1 = score_a1(gold_100, preds_1, self.lex)
        self.assertEqual(r1["status"], "pass")
        self.assertEqual(r1["overall"]["correct"], 98)
        self.assertEqual(r1["hard_negative_false_target"]["false_target_count"], 1)

        # Case 2: Change "其他" to a 2nd false-target -> 2/50 = 4% -> FAIL!
        preds_2 = dict(preds_1)
        preds_2["h1"] = _pred_rec("h1", "箱包")
        r2 = score_a1(gold_100, preds_2, self.lex)
        self.assertEqual(r2["status"], "fail")
        self.assertEqual(r2["hard_negative_false_target"]["false_target_count"], 2)

        # Case 3: "其他" > 2% of HN (2/40 = 5%), yet overall 198/200 (99% >= 98%) & HN false-target 0/40 (0% <= 2%) -> PASS!
        gold_200 = [_gold_rec(f"p{i}", "cat:bag", role="positive") for i in range(160)] + [
            _gold_rec(f"h{i}", "cat:non_target", role="hard_negative") for i in range(40)
        ]
        preds_3 = {f"p{i}": _pred_rec(f"p{i}", "箱包") for i in range(160)}
        for i in range(40):
            preds_3[f"h{i}"] = _pred_rec(f"h{i}", "其他" if i < 2 else "非主品类")
        r3 = score_a1(gold_200, preds_3, self.lex)
        self.assertEqual(r3["status"], "pass")
        self.assertEqual(r3["diagnostics"]["hn_other_count"], 2)
        self.assertGreater(r3["diagnostics"]["hn_other_rate"], 0.02)

    # 4. OOV across 2 items -> both wrong, both in same pending review list
    def test_oov_across_two_items_scored_wrong_and_pending_review(self) -> None:
        gold = [
            _gold_rec("o1", "cat:bag", attrs={"material": GoldSlot("value", concept_id="material:calfskin", evidence_type="text")}),
            _gold_rec("o2", "cat:bag", attrs={"material": GoldSlot("value", concept_id="material:calfskin", evidence_type="text")}),
        ]
        preds = {
            "o1": _pred_rec("o1", "箱包", attrs={"material": "合成虚构新皮料"}),
            "o2": _pred_rec("o2", "箱包", attrs={"material": "合成虚构新皮料"}),
        }
        rep = evaluate_suite(lexicon=self.lex, gold_records=gold, predictions=preds, min_support=2)
        self.assertEqual(rep["metrics"]["A2"]["cells"]["箱包.material"]["correct"], 0)
        self.assertEqual(rep["metrics"]["A2"]["cells"]["箱包.material"]["answered"], 2)
        self.assertEqual(rep["metrics"]["A3"]["cells"]["箱包.material"]["correct"], 0)
        pending = [p for p in rep["pending_review"] if p["attr_code"] == "material"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["count"], 2)
        self.assertEqual(pending[0]["reason"], "oov")
        self.assertEqual(pending[0]["lexicon_version"], self.lex.lexicon_version)

    # 5. Multi-value 3-state handling in A6/A7 (Review risk #3) + SQLite round-trip
    def test_multivalue_three_state_a6_a7_and_sqlite_roundtrip(self) -> None:
        gold = [
            _gold_rec("m1", "cat:watch", attrs={"functions": GoldSlot("value", concept_ids=("fn:date", "fn:chrono"), evidence_type="text")}),
            _gold_rec("m2", "cat:watch", attrs={"functions": GoldSlot("value", concept_ids=("fn:date",), evidence_type="text")}),
        ]
        # Case A: m2 predicts extra valid lexicon concept "夜光" in its OWN pure group g_lume -> A6=0, A7 unaffected!
        # Plus m1 has an OOV member "未知功能X" -> goes to oov_grouped_members!
        preds_clean = {
            "m1": _pred_rec(
                "m1",
                "腕表",
                attrs={"functions": ["日期显示", "计时", "未知功能X"]},
                groups={"functions": ["g_date", "g_chrono", "g_oov"]},
                lexicon=self.lex,
            ),
            "m2": _pred_rec(
                "m2",
                "腕表",
                attrs={"functions": ["日历", "夜光"]},
                groups={"functions": ["g_date", "g_lume"]},
                lexicon=self.lex,
            ),
        }
        a6, a7 = score_a6_a7(gold, preds_clean, self.lex)
        self.assertEqual(a6["status"], "pass")
        self.assertEqual(a6["wrong_merge_groups"], 0)
        self.assertEqual(a6["diagnostics"]["extra_lexicon_grouped_members"], 1)
        self.assertEqual(a6["diagnostics"]["oov_grouped_members"], 1)
        self.assertEqual(a7["total_synonym_pairs"], 1)  # (m1, m2) for fn:date
        self.assertEqual(a7["split_pairs"], 0)

        # Case B: m2 puts extra valid lexicon concept "夜光" into g_date -> A6 MUST CATCH wrong merge!
        preds_bad_extra = {
            "m1": preds_clean["m1"],
            "m2": _pred_rec(
                "m2",
                "腕表",
                attrs={"functions": ["日历", "夜光"]},
                groups={"functions": ["g_date", "g_date"]},
                lexicon=self.lex,
            ),
        }
        a6_bad, _ = score_a6_a7(gold, preds_bad_extra, self.lex)
        self.assertEqual(a6_bad["status"], "fail")
        self.assertEqual(a6_bad["wrong_merge_groups"], 1)
        self.assertIn("fn:lume", a6_bad["wrong_merge_details"][0]["true_concepts"])
        self.assertIn("fn:date", a6_bad["wrong_merge_details"][0]["true_concepts"])

        # Case C: SQLite -> adapter -> score full round-trip preserves list and dict shapes!
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "product_intel.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE pi_items (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT,
                    source_record_id TEXT,
                    attributes_json TEXT,
                    groups_json TEXT,
                    matched_node_path_json TEXT,
                    trace_json TEXT,
                    status TEXT,
                    created_at TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO pi_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "it1",
                    "p1",
                    "m1",
                    json.dumps({"functions": {"status": "ok", "value": ["日期显示", "计时"]}}, ensure_ascii=False),
                    json.dumps({"functions": ["g_date", "g_chrono"]}, ensure_ascii=False),
                    json.dumps([{"depth": 0, "name": "root"}, {"depth": 1, "routeGroupName": "腕表"}], ensure_ascii=False),
                    json.dumps({"route": {"category": "腕表"}}, ensure_ascii=False),
                    "completed",
                    "2026-12-12T00:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO pi_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "it2",
                    "p1",
                    "m2",
                    json.dumps({"functions": {"status": "ok", "value": ["日历"]}}, ensure_ascii=False),
                    json.dumps({"functions": {"日历": "g_date"}}, ensure_ascii=False),
                    json.dumps([{"depth": 0, "name": "root"}, {"depth": 1, "routeGroupName": "腕表"}], ensure_ascii=False),
                    json.dumps({"route": {"category": "腕表"}}, ensure_ascii=False),
                    "completed",
                    "2026-12-12T00:00:01Z",
                ),
            )
            conn.commit()
            conn.close()

            exported = export_predictions_from_sqlite(db_path, profile_id="p1")
            preds_rt = {r["record_id"]: validate_prediction_record(r, lexicon=self.lex) for r in exported}
            self.assertEqual(preds_rt["m1"].groups["functions"], ["g_date", "g_chrono"])
            self.assertEqual(preds_rt["m2"].groups["functions"], {"日历": "g_date"})
            a6_rt, a7_rt = score_a6_a7(gold, preds_rt, self.lex)
            self.assertEqual(a6_rt["status"], "pass")
            self.assertEqual(a7_rt["split_pairs"], 0)

    # 6. A10 SQLite -> adapter -> score full chain (0/n, n/0, 0/0, NULL, missing group, conflict, legacy DB, multi-alias)
    def test_a10_full_sqlite_to_score_edge_cases(self) -> None:
        # A. Direct score_a10 edge cases
        # 0/0 -> pass
        snap_00 = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(
                LedgerGroupRecord("g0", "color", "active", 0, True, [], True, 0, True),
                LedgerGroupRecord("g2", "color", "active", 2, True, ["i1", "i1", "i2"], True, 2, True),
            ),
        )
        r00 = score_a10(snap_00)
        self.assertEqual(r00["status"], "pass")
        self.assertEqual(r00["zero_zero_groups"], 1)

        # 0/n -> fail
        snap_0n = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("g0n", "color", "active", 0, True, ["i1", "i2"], True, 2, True),),
        )
        self.assertEqual(score_a10(snap_0n)["status"], "fail")
        self.assertEqual(score_a10(snap_0n)["drift_groups"], 1)

        # n/0 -> fail
        snap_n0 = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gn0", "color", "active", 3, True, [], True, 0, True),),
        )
        self.assertEqual(score_a10(snap_n0)["status"], "fail")
        self.assertEqual(score_a10(snap_n0)["drift_groups"], 1)

        # NULL recorded -> fail (incomplete)
        snap_null = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gnull", "color", "active", None, True, ["i1"], True, 1, True),),
        )
        r_null = score_a10(snap_null)
        self.assertEqual(r_null["status"], "fail")
        self.assertEqual(r_null["incomplete_groups"], 1)

        # Conflict: empty item_keys with non-zero distinct_item_count
        snap_conf = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gconf", "color", "active", 2, True, [], True, 2, True),),
        )
        r_conf = score_a10(snap_conf)
        self.assertEqual(r_conf["status"], "fail")
        self.assertEqual(r_conf["material_conflict_groups"], 1)

        # Missing group (actual_only_group_ids)
        snap_miss = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("g1", "color", "active", 1, True, ["i1"], True, 1, True),),
            actual_only_group_ids=("g_orphan",),
        )
        r_miss = score_a10(snap_miss)
        self.assertEqual(r_miss["status"], "fail")
        self.assertEqual(r_miss["missing_groups"], 1)

        # B. Temp SQLite with materialized hit_count: multi-alias same item, NULL, 0/0, orphan obs
        with tempfile.TemporaryDirectory() as td:
            db_mat = Path(td) / "mat.db"
            conn = sqlite3.connect(str(db_mat))
            conn.executescript(
                """
                CREATE TABLE pi_attr_groups (id TEXT PRIMARY KEY, profile_id TEXT, attr_code TEXT, status TEXT, hit_count INTEGER);
                CREATE TABLE pi_attr_aliases (id TEXT PRIMARY KEY, profile_id TEXT, group_id TEXT, hit_count INTEGER);
                CREATE TABLE pi_item_observations (profile_id TEXT, item_key TEXT, alias_id TEXT);
                """
            )
            # g_ok has 1 item hitting 2 aliases -> distinct count = 1, recorded = 1 -> OK
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_ok', 'p1', 'color', 'active', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a1', 'p1', 'g_ok', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a2', 'p1', 'g_ok', 1)")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'item_same', 'a1')")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'item_same', 'a2')")
            # g_zero: 0/0 -> OK
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_zero', 'p1', 'color', 'active', 0)")
            conn.commit()
            conn.close()

            snap_ok = export_ledger_snapshot_from_sqlite(db_mat, profile_id="p1")
            res_ok = score_a10(snap_ok)
            self.assertEqual(res_ok["status"], "pass")
            self.assertEqual(res_ok["zero_zero_groups"], 1)

            # Now set NULL on g_zero and add orphan observation -> FAIL
            conn = sqlite3.connect(str(db_mat))
            conn.execute("UPDATE pi_attr_groups SET hit_count = NULL WHERE id = 'g_zero'")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a_orphan', 'p1', 'g_deleted', 1)")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'item_x', 'a_orphan')")
            conn.commit()
            conn.close()
            res_bad = score_a10(export_ledger_snapshot_from_sqlite(db_mat, profile_id="p1"))
            self.assertEqual(res_bad["status"], "fail")
            self.assertEqual(res_bad["incomplete_groups"], 1)
            self.assertEqual(res_bad["missing_groups"], 1)

            # C. Legacy DB (NO hit_count column on pi_attr_groups): external hitCount = 0 yet pi_items has 2 members!
            db_leg = Path(td) / "legacy.db"
            conn = sqlite3.connect(str(db_leg))
            conn.executescript(
                """
                CREATE TABLE pi_attr_groups (id TEXT PRIMARY KEY, profile_id TEXT, attr_code TEXT, status TEXT);
                CREATE TABLE pi_attr_aliases (id TEXT PRIMARY KEY, profile_id TEXT, group_id TEXT, hit_count INTEGER);
                CREATE TABLE pi_item_observations (profile_id TEXT, item_key TEXT, alias_id TEXT);
                CREATE TABLE pi_items (id TEXT PRIMARY KEY, profile_id TEXT, source_record_id TEXT, groups_json TEXT, status TEXT);
                """
            )
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_leg', 'p1', 'color', 'active')")
            # External ledger reads 0 (0 observations, 0 alias hits), while pi_items has 2 active items!
            conn.execute("INSERT INTO pi_items VALUES ('i1', 'p1', 'r1', '{\"color\": \"g_leg\"}', 'completed')")
            conn.execute("INSERT INTO pi_items VALUES ('i2', 'p1', 'r2', '{\"color\": \"g_leg\"}', 'completed')")
            conn.commit()
            conn.close()

            snap_leg = export_ledger_snapshot_from_sqlite(db_leg, profile_id="p1")
            res_leg = score_a10(snap_leg)
            self.assertEqual(snap_leg.recorded_source, "store.list_groups.hitCount")
            self.assertEqual(snap_leg.actual_source, "pi_items.groups_json")
            self.assertEqual(res_leg["status"], "fail")
            self.assertEqual(res_leg["drift_groups"], 1)
            self.assertEqual(res_leg["drift_details"][0]["recorded_hit_count"], 0)
            self.assertEqual(res_leg["drift_details"][0]["actual_distinct_items"], 2)

            # D. Legacy DB with NO pi_items -> unverifiable (never self-backfilled!)
            db_unv = Path(td) / "unverifiable.db"
            conn = sqlite3.connect(str(db_unv))
            conn.executescript(
                """
                CREATE TABLE pi_attr_groups (id TEXT PRIMARY KEY, profile_id TEXT, attr_code TEXT, status TEXT);
                CREATE TABLE pi_attr_aliases (id TEXT PRIMARY KEY, profile_id TEXT, group_id TEXT, hit_count INTEGER);
                CREATE TABLE pi_item_observations (profile_id TEXT, item_key TEXT, alias_id TEXT);
                """
            )
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g1', 'p1', 'color', 'active')")
            conn.commit()
            conn.close()
            res_unv = score_a10(export_ledger_snapshot_from_sqlite(db_unv, profile_id="p1"))
            self.assertEqual(res_unv["status"], "unverifiable")

    # 7. A11 Fault Handling & Adapter Non-Whitewashing
    def test_a11_fault_handling_and_adapter_does_not_rewrite_timeout_or_other(self) -> None:
        # Load v4_export.py directly (pure stdlib) so unittest runs with zero third-party deps
        v4_export_path = Path(__file__).resolve().parents[3] / "product_intel" / "v4_export.py"
        spec = importlib.util.spec_from_file_location("_v4_export_stdlib", v4_export_path)
        assert spec is not None and spec.loader is not None
        v4_export_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(v4_export_mod)
        result_to_prediction_record = v4_export_mod.result_to_prediction_record

        # Adapter MUST NOT rewrite "timeout" or "other" to "FAILED"!
        p_timeout = result_to_prediction_record({"recordId": "f1", "status": "timeout", "category": "timeout", "attributes": {}})
        p_other = result_to_prediction_record({"recordId": "f2", "status": "other", "category": "其他", "attributes": {}})
        p_slot_to = result_to_prediction_record(
            {
                "recordId": "f3",
                "status": "ok",
                "category": "腕表",
                "attributes": {"brand": {"status": "timeout", "value": "timeout"}},
            }
        )
        p_real_fail = result_to_prediction_record({"recordId": "f4", "status": "failed", "category": "FAILED", "attributes": {}})
        self.assertEqual(p_timeout["item_status"], "timeout")
        self.assertEqual(p_other["item_status"], "other")
        self.assertEqual(p_slot_to["attributes"]["brand"], "timeout")
        self.assertEqual(p_real_fail["item_status"], "FAILED")

        injections = [
            FaultInjection("f1", "timeout", "record"),
            FaultInjection("f2", "upstream_error", "record"),
            FaultInjection("f3", "json_parse_error", "attribute", "brand"),
            FaultInjection("f4", "timeout", "record"),
            FaultInjection("f5_missing", "upstream_error", "record"),
        ]
        preds = {
            r["record_id"]: validate_prediction_record(r, lexicon=self.lex)
            for r in (p_timeout, p_other, p_slot_to, p_real_fail)
        }
        res = score_a11(injections, preds)
        self.assertEqual(res["status"], "fail")
        self.assertEqual(res["marked_failed"], 1)  # Only f4 properly marked FAILED!
        self.assertEqual(res["total_injected"], 5)

        # Also check SQLite adapter preserves "timeout" / "other" verbatim
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "a11.db"
            conn = sqlite3.connect(str(db))
            conn.executescript(
                """
                CREATE TABLE pi_items (
                    id TEXT PRIMARY KEY, profile_id TEXT, source_record_id TEXT,
                    attributes_json TEXT, groups_json TEXT, matched_node_path_json TEXT,
                    trace_json TEXT, status TEXT, created_at TEXT
                );
                """
            )
            conn.execute(
                "INSERT INTO pi_items VALUES ('i1','p1','f1','{}','{}','[]','{}','timeout','2026-12-12T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO pi_items VALUES ('i2','p1','f2','{}','{}','[]','{}','other','2026-12-12T00:00:01Z')"
            )
            conn.commit()
            conn.close()
            exp = export_predictions_from_sqlite(db, profile_id="p1")
            by_id = {x["record_id"]: x for x in exp}
            self.assertEqual(by_id["f1"]["item_status"], "timeout")
            self.assertEqual(by_id["f2"]["item_status"], "other")

        # When all 3 fault types properly marked FAILED (case-insensitive) -> PASS
        good_preds = {
            "f1": _pred_rec("f1", "failed", item_status="failed"),
            "f2": _pred_rec("f2", "FAILED", item_status="FAILED"),
            "f3": _pred_rec("f3", "腕表", attrs={"brand": "FaIlEd"}),
            "f4": _pred_rec("f4", "FAILED", item_status="FAILED"),
            "f5_missing": _pred_rec("f5_missing", "FAILED", item_status="FAILED"),
        }
        res_ok = score_a11(injections, good_preds)
        self.assertEqual(res_ok["status"], "pass")
        self.assertEqual(res_ok["marked_failed"], 5)

    # 8. Forced exact boundaries, no cross-cell offsetting, A4 excludes model_code/movement_model
    def test_forced_exact_boundaries_no_offsetting_and_a4_scope(self) -> None:
        # Exact boundary checks: exact == passes, off-by-one fails
        for op, tn, td, ok_pair, bad_pair in [
            (">=", 98, 100, (49, 50), (48, 50)),   # A1 overall, A4
            ("<=", 2, 100, (1, 50), (2, 50)),     # A1 HN false-target
            (">=", 95, 100, (19, 20), (18, 20)),  # A2, A8, A9
            (">=", 90, 100, (9, 10), (8, 10)),    # A3, A5
            ("<=", 5, 100, (1, 20), (2, 20)),     # A7
        ]:
            self.assertTrue(check_rate_gate(ok_pair[0], ok_pair[1], op, tn, td))
            self.assertFalse(check_rate_gate(bad_pair[0], bad_pair[1], op, tn, td))

        # No cross-cell offsetting in A2: watch.brand 100/100 + watch.case_material 9/10 (90% < 95%) -> FAIL!
        gold = [
            _gold_rec(
                f"w{i}",
                "cat:watch",
                attrs={
                    "brand": GoldSlot("value", concept_id="brand:starshore", evidence_type="text"),
                    "case_material": (
                        GoldSlot("value", concept_id="material:316l_steel", evidence_type="text")
                        if i < 10
                        else GoldSlot("MISSING", evidence_type="none")
                    ),
                },
            )
            for i in range(100)
        ]
        preds = {}
        for i in range(100):
            cm = "MISSING"
            if i < 9:
                cm = "316L精钢"
            elif i == 9:
                cm = "精钢"  # 1 hypernym error -> 9/10 = 90% < 95%
            preds[f"w{i}"] = _pred_rec(f"w{i}", "腕表", attrs={"brand": "星岸", "case_material": cm})
        a2, _, _ = score_a2_a3_a5(gold, preds, self.lex, min_support=10)
        self.assertEqual(a2["status"], "fail")
        self.assertEqual(a2["failed_cells"], ["腕表.case_material"])

        # A4 MUST exclude model_code & movement_model, and validate all 8 hard params
        p_mov1 = parse_open_value("movement_model", "Cal.A100")
        p_mov2 = parse_open_value("movement_model", "Calibre A100")
        p_mov3 = parse_open_value("movement_model", "机芯型号: A100")
        p_mov_keep = parse_open_value("movement_model", "CALC99")
        self.assertEqual(p_mov1.canonical_key, p_mov2.canonical_key)
        self.assertEqual(p_mov1.canonical_key, p_mov3.canonical_key)
        self.assertEqual(p_mov_keep.canonical_value, "calc99")

        self.assertEqual(
            parse_open_value("ring_or_size", "12号").canonical_key,
            parse_open_value("ring_or_size", "12").canonical_key,
        )
        self.assertNotEqual(
            parse_open_value("ring_or_size", "45cm").canonical_key,
            parse_open_value("ring_or_size", "45").canonical_key,
        )
        self.assertEqual(
            parse_open_value("ring_or_size", "均码").canonical_key,
            parse_open_value("ring_or_size", "F").canonical_key,
        )
        self.assertEqual(
            parse_open_value("water_resistance", "30米").canonical_key,
            parse_open_value("water_resistance", "30m").canonical_key,
        )
        self.assertFalse(parse_open_value("water_resistance", "30").ok)
        self.assertEqual(
            parse_open_value("power_reserve", "60小时").canonical_key,
            parse_open_value("power_reserve", "60h").canonical_key,
        )
        self.assertFalse(parse_open_value("power_reserve", "60").ok)

        # Wrong model_code & movement_model do NOT fail A4 when hard params are right
        gold_a4 = [
            _gold_rec(
                "hp1",
                "cat:watch",
                attrs={
                    "model_code": GoldSlot("value", concept_id="open:model_code:ab-100", evidence_type="text"),
                    "movement_model": GoldSlot("value", concept_id="open:movement_model:a100", evidence_type="text"),
                    "case_diameter_mm": GoldSlot("value", concept_id="open:case_diameter_mm:32.5*24mm", evidence_type="text"),
                    "case_thickness_mm": GoldSlot("value", concept_id="open:case_thickness_mm:11.8mm", evidence_type="text"),
                    "water_resistance": GoldSlot("value", concept_id="open:water_resistance:30m", evidence_type="text"),
                    "power_reserve": GoldSlot("value", concept_id="open:power_reserve:60h", evidence_type="text"),
                },
            )
        ]
        preds_a4 = {
            "hp1": _pred_rec(
                "hp1",
                "腕表",
                attrs={
                    "model_code": "WRONG-999",
                    "movement_model": "WRONG-CAL",
                    "case_diameter_mm": "32.50×24.0 毫米",
                    "case_thickness_mm": "11.80mm",
                    "water_resistance": "30米",
                    "power_reserve": "60小时",
                },
            )
        }
        r_a4 = score_a4(gold_a4, preds_a4, self.lex)
        self.assertEqual(r_a4["status"], "pass")
        self.assertEqual(r_a4["answered"], 4)
        self.assertEqual(r_a4["correct"], 4)

        # Multi-value mismatched group list length raises SchemaValidationError
        with self.assertRaises(SchemaValidationError):
            validate_prediction_record(
                {
                    "record_id": "bad_mv",
                    "category": "腕表",
                    "attributes": {"functions": ["日期显示", "计时"]},
                    "groups": {"functions": ["g1"]},
                },
                lexicon=self.lex,
            )

    # 9. JSON and Markdown share the exact same gate decision object + CLI end-to-end
    def test_json_and_markdown_share_single_decision_table(self) -> None:
        from tools.attr_eval.cli import main as cli_main

        gold = [_gold_rec(f"r{i}", "cat:watch") for i in range(10)]
        preds = {f"r{i}": _pred_rec(f"r{i}", "腕表") for i in range(10)}
        report = evaluate_suite(lexicon=self.lex, gold_records=gold, predictions=preds)
        md = render_markdown_report(report)
        gate_names = [g["metric"] for g in report["gates"]]
        self.assertEqual(gate_names, [f"A{i}" for i in range(1, 12)])
        for g in report["gates"]:
            self.assertIn(f"| {g['metric']} | {g['threshold']} | {g['status']} |", md)

        # CLI validate-lexicon & score smoke test
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            gold_p = td_p / "gold.jsonl"
            pred_p = td_p / "preds.jsonl"
            out_json = td_p / "report.json"
            out_md = td_p / "report.md"
            out_pend = td_p / "pending.json"
            gold_p.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "schema_version": "attr-gold-v3",
                            "lexicon_version": self.lex.lexicon_version,
                            "record_id": f"r{i}",
                            "role": "positive" if i < 50 else "hard_negative",
                            "category_concept_id": "cat:watch" if i < 50 else "cat:non_target",
                            "attributes": (
                                {
                                    "brand": {"status": "value", "concept_id": "brand:starshore", "evidence_type": "text"},
                                    "case_diameter_mm": {"status": "value", "concept_id": "open:case_diameter_mm:40mm", "evidence_type": "text"},
                                    "dial_color": {"status": "value", "concept_id": "color:black", "evidence_type": "visual"},
                                }
                                if i < 50
                                else {}
                            ),
                        },
                        ensure_ascii=False,
                    )
                    for i in range(100)
                )
                + "\n",
                encoding="utf-8",
            )
            pred_p.write_text(
                "\n".join(
                    json.dumps(
                        {
                            "record_id": f"r{i}",
                            "item_status": "ok",
                            "category": "腕表" if i < 50 else "非主品类",
                            "attributes": (
                                {"brand": "星岸", "case_diameter_mm": "40.0毫米", "dial_color": "黑盘"}
                                if i < 50
                                else {}
                            ),
                            "groups": (
                                {"brand": "g_brand_ss", "case_diameter_mm": "g_40mm", "dial_color": "g_black"}
                                if i < 50
                                else {}
                            ),
                        },
                        ensure_ascii=False,
                    )
                    for i in range(100)
                )
                + "\n",
                encoding="utf-8",
            )
            rc_val = cli_main(["validate-lexicon", "--lexicon", str(FIXTURE_LEXICON_PATH)])
            self.assertEqual(rc_val, 0)
            rc_sc = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(FIXTURE_LEXICON_PATH),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(pred_p),
                    "--out-json",
                    str(out_json),
                    "--out-md",
                    str(out_md),
                    "--out-pending",
                    str(out_pend),
                ]
            )
            self.assertEqual(rc_sc, 0)
            self.assertTrue(out_json.is_file() and out_md.is_file() and out_pend.is_file())


def shrink_failing_items(items: list[Any], predicate: Callable[[list[Any]], bool]) -> list[Any]:
    """Delta-debugging shrinker: returns a minimal sublist for which `predicate(sub)` stays True."""
    cur = list(items)
    changed = True
    while changed and len(cur) > 1:
        changed = False
        for i in range(len(cur)):
            cand = cur[:i] + cur[i + 1 :]
            if predicate(cand):
                cur = cand
                changed = True
                break
    return cur


class TestAttrEvalPropertyBased(unittest.TestCase):
    """64 seeds x 200 scenarios = 12,800 randomized property-based adversarial scenarios."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = _load_fixture_lexicon()

    def test_12800_randomized_property_scenarios(self) -> None:
        """Run 64 seeds x 200 randomized scenarios rotating across all required properties."""
        counts = {
            "norm_and_trademark": 0,
            "hypernym_and_reverse_refinement": 0,
            "color_cross_coarse_and_hardware": 0,
            "multi_axis_hard_params": 0,
            "thresholds_small_sample_missing_abstain": 0,
            "multivalue_and_grouping_a6_a7": 0,
            "consistency_a8_a9": 0,
            "ledger_a10_and_fault_a11": 0,
        }

        hierarchy_pairs = [
            ("case_material", "腕表", "material:316l_steel", "316L精钢", "material:steel", "精钢"),
            ("case_material", "腕表", "material:904l_steel", "904L精钢", "material:steel", "精钢"),
            ("case_material", "腕表", "material:steel_gold_plated", "不锈钢镀金", "material:steel", "不锈钢"),
            ("material", "箱包", "material:calfskin", "小牛皮", "material:cowhide", "牛皮"),
            ("material", "箱包", "material:cowhide", "牛皮", "material:leather", "皮革"),
            ("material", "箱包", "material:grained_cowhide", "粒面牛皮", "material:cowhide", "牛皮"),
            ("material", "服装", "material:merino_wool", "美利奴羊毛", "material:wool", "羊毛"),
            ("movement_type", "腕表", "movement:auto_mech", "自动机械", "movement:mech", "机械"),
            ("movement_type", "腕表", "movement:manual_mech", "手动机械", "movement:mech", "机械"),
            ("crystal_material", "腕表", "crystal:sapphire_ar", "防眩蓝宝石水晶玻璃", "crystal:sapphire", "蓝宝石水晶玻璃"),
            ("metal", "首饰/饰品", "metal:18k_rose_gold", "18K玫瑰金", "metal:rose_gold", "玫瑰金"),
            ("metal", "首饰/饰品", "metal:pt950", "950铂金", "metal:platinum", "铂金"),
            ("metal", "首饰/饰品", "metal:s925", "925银", "metal:silver", "银"),
        ]
        cat_label_to_id = {
            "腕表": "cat:watch",
            "箱包": "cat:bag",
            "首饰/饰品": "cat:jewelry",
            "服装": "cat:apparel",
            "鞋靴": "cat:shoe",
            "配饰": "cat:accessory",
        }
        color_classes = [
            ("color:black", ["黑色", "黑"], ["黑色五金", "黑扣"]),
            ("color:white", ["白色", "米白", "象牙白"], ["白色五金", "白扣"]),
            ("color:grey", ["灰色", "银灰", "深灰"], ["灰色五金", "枪灰扣", "枪灰色五金"]),
            ("color:blue", ["蓝色", "深蓝", "藏青色"], ["蓝色五金"]),
            ("color:red", ["红色", "酒红"], ["红色五金"]),
            ("color:pink", ["粉色", "玫红"], ["粉色五金"]),
            ("color:orange", ["橙色", "橙红"], ["橙色五金"]),
            ("color:beige", ["米色", "卡其色"], ["米色五金"]),
            ("color:gold", ["金色", "香槟金", "浅金"], ["金色五金", "金扣", "浅金色五金"]),
            ("color:rose_gold", ["玫瑰金色", "玫瑰金"], ["玫瑰金五金", "玫瑰金扣"]),
            ("color:silver", ["银色", "银白", "白金色"], ["银色五金", "银扣", "钯金色五金"]),
        ]
        fn_pool = [
            ("fn:date", ["日期显示", "日历"]),
            ("fn:chrono", ["计时", "码表"]),
            ("fn:lume", ["夜光", "荧光"]),
            ("fn:moonphase", ["月相", "月相显示"]),
            ("fn:gmt", ["双时区", "GMT"]),
            ("fn:day", ["星期显示"]),
        ]

        total_executed = 0
        for seed in range(PROPERTY_SEEDS):
            rng = random.Random(20261212 + seed * 9973)
            for idx in range(SCENARIOS_PER_SEED):
                total_executed += 1
                kind = idx % 8

                if kind == 0:
                    # Property 1: Format normalization equivalence, idempotency, TM vs model_code
                    counts["norm_and_trademark"] += 1
                    left = rng.choice(["Orbit", "Star", "星岸", "月湾", "Alpha9", "100"])
                    right = rng.choice(["Line", "Pro", "系列", "版", "200"])
                    zw = rng.choice(["", "\u200b", "\ufeff"])
                    sp1 = rng.choice(["", " ", "  ", "\u3000"])
                    sp2 = rng.choice(["", " ", "  ", "\u3000"])
                    tm_explicit = f"{left}{sp1}{zw}™{sp2}{right}"
                    tm_fullwidth = f"{left} ＴＭ {right}"
                    tm_attached = f"{left}TM{right}"
                    n1 = normalize_format(tm_explicit)
                    n2 = normalize_format(tm_fullwidth)
                    n3 = normalize_format(tm_attached)
                    self.assertEqual(n1, n2, f"seed={seed} idx={idx}: {tm_explicit!r} vs {tm_fullwidth!r}")
                    self.assertEqual(n1, n3, f"seed={seed} idx={idx}: {tm_explicit!r} vs {tm_attached!r}")
                    self.assertEqual(normalize_format(n1), n1, f"Non-idempotent norm: {n1!r}")

                    # Standalone TM segment in model_code MUST NOT be swallowed
                    seg1 = rng.choice(["AB", "XY", "M9", "K7"])
                    seg2 = str(rng.randint(10, 99))
                    seg3 = str(rng.randint(10, 99))
                    mc = f"{seg1} {seg2} TM {seg3}"
                    mc_norm = normalize_format(mc, attr_code="model_code")
                    self.assertEqual(mc_norm, f"{seg1.lower()} {seg2} tm {seg3}")
                    self.assertNotEqual(mc_norm, f"{seg1.lower()} {seg2}tm{seg3}")
                    # 3ATM + ASCII preserves single space; 3ATM + CJK strips CJK-adjacent space
                    ascii_tok = rng.choice(["Waterproof", "Steel", "Line"])
                    self.assertEqual(normalize_format(f"{seg2}ATM {ascii_tok}"), f"{seg2}atm {ascii_tok.lower()}")
                    self.assertEqual(normalize_format(f"{seg2}ATM 防水"), f"{seg2}atm防水")
                    w1, w2 = rng.choice(["New", "Star", "Blue"]), rng.choice(["Wave", "Line", "Moon"])
                    self.assertNotEqual(normalize_format(f"{w1} {w2}"), normalize_format(f"{w1}{w2}"))

                elif kind == 1:
                    # Property 2: Hypernym substitution (child->parent) AND reverse refinement (parent->child) MUST score WRONG
                    counts["hypernym_and_reverse_refinement"] += 1
                    attr, cat_lbl, child_id, child_surf, parent_id, parent_surf = rng.choice(hierarchy_pairs)
                    cat_id = cat_label_to_id[cat_lbl]
                    direction = rng.choice(["hypernym_sub", "reverse_refine"])
                    if direction == "hypernym_sub":
                        g_cid, p_surf = child_id, parent_surf
                    else:
                        g_cid, p_surf = parent_id, child_surf
                    gold = [_gold_rec("r1", cat_id, attrs={attr: GoldSlot("value", concept_id=g_cid, evidence_type="text")})]
                    preds = {"r1": _pred_rec("r1", cat_lbl, attrs={attr: p_surf}, lexicon=self.lex)}
                    a2, a3, _ = score_a2_a3_a5(gold, preds, self.lex, min_support=1)
                    cell = a2["cells"][f"{cat_lbl}.{attr}"]
                    self.assertEqual(cell["correct"], 0, f"seed={seed} {direction} {child_id}/{parent_id} must fail")
                    self.assertEqual(cell["answered"], 1)
                    self.assertEqual(cell["hierarchy_errors"], 1)
                    self.assertEqual(a3["cells"][f"{cat_lbl}.{attr}"]["correct"], 0)

                elif kind == 2:
                    # Property 3: Color cross-coarse-class mismatch & hardware_color 16-class mapping
                    counts["color_cross_coarse_and_hardware"] += 1
                    c_a, c_b = rng.sample(color_classes, 2)
                    use_hw = rng.choice([True, False])
                    attr = "hardware_color" if use_hw else "color"
                    same_class = rng.choice([True, False])
                    if same_class:
                        pred_surf = rng.choice(c_a[2] if use_hw else c_a[1])
                        expected_ok = 1
                    else:
                        pred_surf = rng.choice(c_b[2] if use_hw else c_b[1])
                        expected_ok = 0
                    ev_type = rng.choice(["text", "visual"])
                    gold = [_gold_rec("c1", "cat:bag", attrs={attr: GoldSlot("value", concept_id=c_a[0], evidence_type=ev_type)})]
                    preds = {"c1": _pred_rec("c1", "箱包", attrs={attr: pred_surf}, lexicon=self.lex)}
                    a2, _, a5 = score_a2_a3_a5(gold, preds, self.lex, min_support=1)
                    if ev_type == "text":
                        self.assertEqual(a2["cells"][f"箱包.{attr}"]["correct"], expected_ok)
                    else:
                        self.assertEqual(a5["cells"][f"箱包.{attr}"]["correct"], expected_ok)

                elif kind == 3:
                    # Property 4: Multi-axis hard params order preservation, trailing zeros, missing unit
                    counts["multi_axis_hard_params"] += 1
                    # Pick 3 distinct positive numbers so swapping axes is guaranteed distinct
                    nums = rng.sample(range(5, 60), 3)
                    a_n, b_n, c_n = nums[0], nums[1], nums[2]
                    unit_in, unit_norm = rng.choice([("cm", "cm"), ("厘米", "cm"), ("mm", "mm"), ("毫米", "mm")])
                    sep = rng.choice(["×", "*", "x", " × "])
                    tail = rng.choice(["", ".0", ".00"])
                    gold_key = f"open:dimensions_cm:{a_n}*{b_n}*{c_n}{unit_norm}"
                    gold = [_gold_rec("d1", "cat:bag", attrs={"dimensions_cm": GoldSlot("value", concept_id=gold_key, evidence_type="text")})]

                    mode_case = rng.choice(["exact_equiv", "swapped_axis", "missing_unit", "bare_on_missing"])
                    if mode_case == "exact_equiv":
                        raw_p = f"{a_n}{tail}{sep}{b_n}{tail}{sep}{c_n}{tail} {unit_in}"
                        exp_ok = 1
                    elif mode_case == "swapped_axis":
                        raw_p = f"{c_n}{sep}{b_n}{sep}{a_n}{unit_in}"
                        exp_ok = 0
                    elif mode_case == "missing_unit":
                        raw_p = f"{a_n}{sep}{b_n}{sep}{c_n}"
                        exp_ok = 0
                    else:
                        gold = [_gold_rec("d1", "cat:bag", attrs={"dimensions_cm": GoldSlot("MISSING", evidence_type="none")})]
                        raw_p = f"{a_n}{sep}{b_n}"
                        exp_ok = 0

                    preds = {"d1": _pred_rec("d1", "箱包", attrs={"dimensions_cm": raw_p}, lexicon=self.lex)}
                    a4 = score_a4(gold, preds, self.lex)
                    self.assertEqual(a4["answered"], 1)
                    self.assertEqual(a4["correct"], exp_ok, f"seed={seed} mode={mode_case} raw={raw_p!r}")

                elif kind == 4:
                    # Property 5: Exact thresholds vs Fraction oracle, small sample (9/10/11), missing rows, abstention
                    counts["thresholds_small_sample_missing_abstain"] += 1
                    sub_case = idx % 3
                    if sub_case == 0:
                        # A1 exact oracle with random mix of pos, HN, false-target, "other", missing rows, FAILED
                        n_pos = rng.randint(20, 60)
                        n_hn = rng.randint(10, 50)
                        gold = [_gold_rec(f"p{i}", "cat:watch", role="positive") for i in range(n_pos)] + [
                            _gold_rec(f"h{i}", "cat:non_target", role="hard_negative") for i in range(n_hn)
                        ]
                        preds = {}
                        exp_ok = 0
                        exp_hn_ft = 0
                        for i in range(n_pos):
                            r = rng.random()
                            if r < 0.96:
                                preds[f"p{i}"] = _pred_rec(f"p{i}", "腕表")
                                exp_ok += 1
                            elif r < 0.98:
                                preds[f"p{i}"] = _pred_rec(f"p{i}", "MISSING")
                            elif r < 0.99:
                                preds[f"p{i}"] = _pred_rec(f"p{i}", "FAILED", item_status="FAILED")
                            else:
                                pass  # missing row!
                        for i in range(n_hn):
                            r = rng.random()
                            if r < 0.92:
                                preds[f"h{i}"] = _pred_rec(f"h{i}", "非主品类")
                                exp_ok += 1
                            elif r < 0.95:
                                preds[f"h{i}"] = _pred_rec(f"h{i}", "箱包")
                                exp_hn_ft += 1
                            elif r < 0.98:
                                preds[f"h{i}"] = _pred_rec(f"h{i}", "其他")
                            else:
                                pass  # missing row!
                        res = score_a1(gold, preds, self.lex)
                        exp_pass = (Fraction(exp_ok, n_pos + n_hn) >= Fraction(98, 100)) and (
                            Fraction(exp_hn_ft, n_hn) <= Fraction(2, 100)
                        )
                        self.assertEqual(res["overall"]["correct"], exp_ok)
                        self.assertEqual(res["hard_negative_false_target"]["false_target_count"], exp_hn_ft)
                        self.assertEqual(res["status"] == "pass", exp_pass)
                    elif sub_case == 1:
                        # Small sample boundary 9 vs 10 vs 11 + abstention + missing rows
                        sup = rng.choice([9, 10, 11])
                        n_miss_row = rng.randint(0, 2)
                        n_abstain = rng.randint(0, sup - n_miss_row)
                        n_ans = sup - n_miss_row - n_abstain
                        n_ok = rng.randint(0, n_ans) if n_ans > 0 else 0
                        gold = [
                            _gold_rec(
                                f"s{i}",
                                "cat:bag",
                                attrs={"material": GoldSlot("value", concept_id="material:calfskin", evidence_type="text")},
                            )
                            for i in range(sup)
                        ]
                        preds = {}
                        for i in range(sup):
                            if i < n_ok:
                                preds[f"s{i}"] = _pred_rec(f"s{i}", "箱包", attrs={"material": "小牛皮革"})
                            elif i < n_ans:
                                preds[f"s{i}"] = _pred_rec(f"s{i}", "箱包", attrs={"material": "牛皮"})
                            elif i < n_ans + n_abstain:
                                preds[f"s{i}"] = _pred_rec(f"s{i}", "箱包", attrs={"material": "MISSING"})
                            else:
                                pass  # missing row
                        a2, a3, _ = score_a2_a3_a5(gold, preds, self.lex, min_support=10)
                        c2 = a2["cells"]["箱包.material"]
                        c3 = a3["cells"]["箱包.material"]
                        self.assertEqual(c2["support"], sup)
                        self.assertEqual(c2["correct"], n_ok)
                        self.assertEqual(c2["answered"], n_ans)
                        if sup < 10:
                            self.assertEqual(c2["status"], "report_only")
                            self.assertEqual(c3["status"], "report_only")
                        else:
                            if n_ans == 0:
                                self.assertEqual(c2["status"], "no_prediction")
                            else:
                                self.assertEqual(c2["status"] == "pass", Fraction(n_ok, n_ans) >= Fraction(95, 100))
                            self.assertEqual(c3["status"] == "pass", Fraction(n_ok, sup) >= Fraction(90, 100))
                    else:
                        # A5 visual pool: judgeable + unverifiable + MISSING hallucination + full abstention
                        sup = rng.choice([9, 10, 12])
                        n_unv = rng.randint(1, 3)
                        n_miss_hall = rng.randint(0, 2)
                        all_abstain = rng.choice([True, False])
                        gold = (
                            [
                                _gold_rec(f"v{i}", "cat:bag", attrs={"color": GoldSlot("value", concept_id="color:black", evidence_type="visual")})
                                for i in range(sup)
                            ]
                            + [
                                _gold_rec(f"u{i}", "cat:bag", attrs={"color": GoldSlot("unverifiable", evidence_type="visual")})
                                for i in range(n_unv)
                            ]
                            + [
                                _gold_rec(f"m{i}", "cat:bag", attrs={"color": GoldSlot("MISSING", evidence_type="none")})
                                for i in range(n_miss_hall)
                            ]
                        )
                        preds = {}
                        exp_ok = 0
                        exp_ans = 0
                        exp_cov = 0
                        for i in range(sup):
                            if all_abstain:
                                preds[f"v{i}"] = _pred_rec(f"v{i}", "箱包", attrs={"color": "MISSING"})
                            else:
                                hit = rng.random() < 0.85
                                preds[f"v{i}"] = _pred_rec(f"v{i}", "箱包", attrs={"color": "黑" if hit else "白色"})
                                exp_ans += 1
                                exp_cov += 1
                                if hit:
                                    exp_ok += 1
                        for i in range(n_unv):
                            # Even answering on unverifiable MUST be excluded from A5!
                            preds[f"u{i}"] = _pred_rec(f"u{i}", "箱包", attrs={"color": "红色"})
                        for i in range(n_miss_hall):
                            if not all_abstain:
                                preds[f"m{i}"] = _pred_rec(f"m{i}", "箱包", attrs={"color": "黑色"})
                                exp_ans += 1
                            else:
                                preds[f"m{i}"] = _pred_rec(f"m{i}", "箱包", attrs={"color": "MISSING"})
                        _, _, a5 = score_a2_a3_a5(gold, preds, self.lex, min_support=10)
                        c5 = a5["cells"]["箱包.color"]
                        self.assertEqual(c5["excluded_unverifiable"], n_unv)
                        self.assertEqual(c5["coverage_num"], exp_cov)
                        self.assertEqual(c5["coverage_den"], sup)
                        self.assertEqual(c5["answered"], exp_ans)
                        self.assertEqual(c5["correct"], exp_ok)
                        if sup < 10:
                            self.assertEqual(c5["status"], "report_only")
                        elif exp_ans == 0:
                            self.assertEqual(c5["status"], "no_prediction")
                        else:
                            self.assertEqual(c5["status"] == "pass", Fraction(exp_ok, exp_ans) >= Fraction(90, 100))

                elif kind == 5:
                    # Property 6: A6 & A7 cross-checked against independent brute-force pair-enumeration oracle
                    counts["multivalue_and_grouping_a6_a7"] += 1
                    n_items = rng.randint(4, 10)
                    gold = []
                    preds = {}
                    oracle_scalar: list[tuple[str, str, str, str]] = []
                    oracle_mv: list[tuple[str, str, str, str, bool]] = []
                    gid_pool = [f"g{k}" for k in range(rng.randint(2, 5))]
                    mat_choices = [
                        ("material:calfskin", "小牛皮"),
                        ("material:cowhide", "牛皮"),
                        ("material:leather", "皮革"),
                    ]
                    for i in range(n_items):
                        rid = f"it{i}"
                        is_watch = (i % 2 == 0)
                        if is_watch:
                            chosen_fns = rng.sample(fn_pool, rng.randint(1, 3))
                            gold_fn_ids = tuple(c for c, _ in chosen_fns)
                            gold.append(
                                _gold_rec(
                                    rid,
                                    "cat:watch",
                                    attrs={
                                        "case_material": GoldSlot("value", concept_id="material:316l_steel", evidence_type="text"),
                                        "functions": GoldSlot("value", concept_ids=gold_fn_ids, evidence_type="text"),
                                    },
                                )
                            )
                            pred_fns: list[str] = []
                            pred_fn_gids: list[str | None] = []
                            for fc, surfs in chosen_fns:
                                g_f = rng.choice(gid_pool)
                                pred_fns.append(rng.choice(surfs))
                                pred_fn_gids.append(g_f)
                                oracle_mv.append((rid, "functions", fc, g_f, True))
                            # Optionally inject an extra lexicon function or OOV
                            if rng.random() < 0.3:
                                extra_cands = [x for x in fn_pool if x[0] not in gold_fn_ids]
                                if extra_cands:
                                    ec, esurfs = rng.choice(extra_cands)
                                    eg = rng.choice(gid_pool)
                                    pred_fns.append(rng.choice(esurfs))
                                    pred_fn_gids.append(eg)
                                    oracle_mv.append((rid, "functions", ec, eg, False))
                            if rng.random() < 0.2:
                                pred_fns.append("合成未知功能")
                                pred_fn_gids.append(rng.choice(gid_pool))
                            # Shuffle (val, gid) pairs together to verify order independence
                            combined = list(zip(pred_fns, pred_fn_gids))
                            rng.shuffle(combined)
                            g_cm = rng.choice(gid_pool)
                            oracle_scalar.append((rid, "case_material", "material:316l_steel", g_cm))
                            preds[rid] = _pred_rec(
                                rid,
                                "腕表",
                                attrs={
                                    "case_material": rng.choice(["316L精钢", "精钢"]),
                                    "functions": [x for x, _ in combined],
                                },
                                groups={
                                    "case_material": g_cm,
                                    "functions": [y for _, y in combined],
                                },
                                lexicon=self.lex,
                            )
                        else:
                            # Cross-category material (bag vs apparel)
                            cat_id, cat_lbl = rng.choice([("cat:bag", "箱包"), ("cat:accessory", "配饰")])
                            mc, msurf = rng.choice(mat_choices)
                            g_m = rng.choice(gid_pool)
                            gold.append(_gold_rec(rid, cat_id, attrs={"material": GoldSlot("value", concept_id=mc, evidence_type="text")}))
                            oracle_scalar.append((rid, "material", mc, g_m))
                            preds[rid] = _pred_rec(
                                rid,
                                cat_lbl,
                                attrs={"material": msurf},
                                groups={"material": g_m},
                                lexicon=self.lex,
                            )
                    a6, a7 = score_a6_a7(gold, preds, self.lex)
                    exp_wm, exp_split, exp_total = _naive_a6_a7_oracle(oracle_scalar, oracle_mv)
                    self.assertEqual(a6["wrong_merge_groups"], exp_wm, f"seed={seed} idx={idx} A6 oracle mismatch")
                    self.assertEqual(a7["split_pairs"], exp_split, f"seed={seed} idx={idx} A7 split mismatch")
                    self.assertEqual(a7["total_synonym_pairs"], exp_total, f"seed={seed} idx={idx} A7 total mismatch")
                    if exp_total > 0:
                        self.assertEqual(a7["status"] == "pass", Fraction(exp_split, exp_total) <= Fraction(5, 100))

                elif kind == 6:
                    # Property 7: A8/A9 group-ID rename invariance, cross-group move, function swap, missing rows
                    counts["consistency_a8_a9"] += 1
                    exp_ids = [f"k{i}" for i in range(6)]
                    run_a: dict[str, PredictionRecord] = {}
                    run_b: dict[str, PredictionRecord] = {}
                    # Build random group ID bijection
                    perm_map = {f"ga{j}": f"gb_{rng.randint(100, 999)}_{j}" for j in range(4)}
                    for i, rid in enumerate(exp_ids):
                        g_c = f"ga{i % 2}"
                        run_a[rid] = _pred_rec(
                            rid,
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": g_c, "functions": ["ga2", "ga3"]},
                            lexicon=self.lex,
                        )
                        run_b[rid] = _pred_rec(
                            rid,
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["计时", "日期显示"]},
                            groups={"dial_color": perm_map[g_c], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=self.lex,
                        )
                    mutation = rng.choice(["rename_only", "move_member", "swap_fn_group", "drop_one", "drop_both"])
                    if mutation == "rename_only":
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, self.lex)
                        self.assertEqual(res["status"], "pass")
                        self.assertEqual(res["consistent_attributes"], 2)
                    elif mutation == "move_member":
                        run_b["k0"] = _pred_rec(
                            "k0",
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": perm_map["ga1"], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=self.lex,
                        )
                        res = score_a8_or_a9("A9", run_a, run_b, exp_ids, self.lex)
                        self.assertIn("dial_color", res["divergent_attributes"])
                        self.assertEqual(res["status"], "fail")
                    elif mutation == "swap_fn_group":
                        # Swap k0's function groups so k0's 日期显示 lands in k1..k5's 计时 group!
                        run_b["k0"] = _pred_rec(
                            "k0",
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": perm_map["ga0"], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=self.lex,
                        )
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, self.lex)
                        self.assertIn("functions", res["divergent_attributes"])
                        self.assertEqual(res["status"], "fail")
                    elif mutation == "drop_one":
                        del run_b["k5"]
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, self.lex)
                        self.assertEqual(res["status"], "fail")
                        self.assertEqual(res["missing_expected_ids_b"], ["k5"])
                    else:
                        # Both sides miss k5 -> STILL must fail!
                        del run_a["k5"]
                        del run_b["k5"]
                        res = score_a8_or_a9("A9", run_a, run_b, exp_ids, self.lex)
                        self.assertEqual(res["status"], "fail")
                        self.assertEqual(res["missing_expected_ids_a"], ["k5"])
                        self.assertEqual(res["missing_expected_ids_b"], ["k5"])

                else:
                    # Property 8: A10 ledger & A11 fault injection randomized checks
                    counts["ledger_a10_and_fault_a11"] += 1
                    if idx % 16 == 7:
                        # A10 randomized group set with exact oracle
                        groups_list: list[LedgerGroupRecord] = []
                        should_pass = True
                        n_g = rng.randint(2, 5)
                        for gi in range(n_g):
                            case_t = rng.choice(["exact", "0_0", "0_n", "n_0", "null", "conflict", "multi_alias"])
                            if case_t == "exact":
                                k = rng.randint(1, 5)
                                keys = [f"item_{x}" for x in range(k)]
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", k, True, keys, True, k, True))
                            elif case_t == "0_0":
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", 0, True, [], True, 0, True))
                            elif case_t == "multi_alias":
                                keys = ["item_a", "item_a", "item_b", "item_b"]
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", 2, True, keys, True, 2, True))
                            elif case_t == "0_n":
                                should_pass = False
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", 0, True, ["item_1"], True, 1, True))
                            elif case_t == "n_0":
                                should_pass = False
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", 2, True, [], True, 0, True))
                            elif case_t == "null":
                                should_pass = False
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", None, True, ["item_1"], True, 1, True))
                            else:
                                should_pass = False
                                groups_list.append(LedgerGroupRecord(f"g{gi}", "color", "active", 2, True, [], True, 2, True))
                        orphan = ("g_missing",) if rng.random() < 0.2 else ()
                        if orphan:
                            should_pass = False
                        snap = LedgerSnapshot("pi_attr_groups.hit_count", "pi_item_observations_join_aliases", tuple(groups_list), actual_only_group_ids=orphan)
                        r10 = score_a10(snap)
                        self.assertEqual(r10["status"] == "pass", should_pass, f"seed={seed} idx={idx} A10 mismatch: {r10}")
                    else:
                        # A11 randomized fault injection
                        ftype = rng.choice(["timeout", "upstream_error", "json_parse_error"])
                        scope = rng.choice(["record", "attribute"])
                        inj = FaultInjection("rf1", ftype, scope, "brand" if scope == "attribute" else None)
                        outcome = rng.choice(["proper_failed", "timeout_str", "other_str", "ok_swallow", "missing_row"])
                        preds_f: dict[str, PredictionRecord] = {}
                        if outcome == "proper_failed":
                            if scope == "record":
                                preds_f["rf1"] = _pred_rec("rf1", "FAILED", item_status="failed")
                            else:
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "FAILED"})
                        elif outcome == "timeout_str":
                            if scope == "record":
                                preds_f["rf1"] = _pred_rec("rf1", "timeout", item_status="timeout")
                            else:
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "timeout"})
                        elif outcome == "other_str":
                            if scope == "record":
                                preds_f["rf1"] = _pred_rec("rf1", "其他", item_status="other")
                            else:
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "other"})
                        elif outcome == "ok_swallow":
                            preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "星岸"})
                        # else missing_row: preds_f remains empty
                        r11 = score_a11([inj], preds_f)
                        self.assertEqual(r11["status"] == "pass", outcome == "proper_failed")

        self.assertEqual(total_executed, PROPERTY_SEEDS * SCENARIOS_PER_SEED)
        self.assertEqual(total_executed, 12800)
        self.assertTrue(all(v == 1600 for v in counts.values()), f"Expected balanced counts: {counts}")


if __name__ == "__main__":
    unittest.main()
