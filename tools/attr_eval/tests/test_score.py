"""Comprehensive unit, regression, 12,800-scenario official-v3 property-based, and end-to-end smoke tests.

Uses ONLY Python standard library (`unittest`, `random`, `fractions`, `itertools`, `sqlite3`, `tempfile`, `hashlib`).
- `TestAttrEvalUnitAndRegression`: deterministic unit tests on BOTH the retained synthetic fixture
  AND the official published v3 lexicon bundle (`docs/attr-vocab/v3/`), plus strict `truth_schema_v3.json`
  validation and legacy-format rejection tests.
- `TestAttrEvalPropertyBased`: 64 seeds x 200 scenarios = 12,800 randomized property scenarios
  running directly against the official published v3 lexicon (`docs/attr-vocab/v3/concepts.json`),
  cross-checked against independent `Fraction` and brute-force pair-enumeration oracles.
- `TestOfficialV3EndToEndSmoke`: randomly synthesized `truth_schema_v3` gold + predictions + A8/A9/A10/A11
  built solely from public `docs/attr-vocab/v3/` files (zero real records) exercising the full CLI pipeline.
"""

from __future__ import annotations

from copy import deepcopy
from fractions import Fraction
import hashlib
import importlib.util
from itertools import combinations
import json
from pathlib import Path
import random
import shutil
import sqlite3
import tempfile
import unittest
from typing import Any, Callable

from tools.attr_eval.adapter_product_intel import (
    export_ledger_snapshot_from_sqlite,
    export_predictions_from_sqlite,
)
from tools.attr_eval.cli import main as cli_main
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

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURE_LEXICON_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "synthetic_lexicon_v3.json"
OFFICIAL_VOCAB_DIR = REPO_ROOT / "docs" / "attr-vocab" / "v3"
OFFICIAL_CONCEPTS_PATH = OFFICIAL_VOCAB_DIR / "concepts.json"

PROPERTY_SEEDS = 64
SCENARIOS_PER_SEED = 200  # 64 * 200 = 12,800 property scenarios

_OFFICIAL_LEXICON_CACHE: ConceptLexicon | None = None


def _load_fixture_lexicon() -> ConceptLexicon:
    return load_lexicon(FIXTURE_LEXICON_PATH, verify_sha256=True)


def _load_official_lexicon() -> ConceptLexicon:
    global _OFFICIAL_LEXICON_CACHE
    if _OFFICIAL_LEXICON_CACHE is None:
        _OFFICIAL_LEXICON_CACHE = load_lexicon(OFFICIAL_CONCEPTS_PATH, verify_sha256=True)
    return _OFFICIAL_LEXICON_CACHE


def _rec_id(n: int) -> str:
    return f"rec_{n:08x}"


def _fake_img_sha(tag: str) -> str:
    return hashlib.sha256(f"synthetic-smoke-img:{tag}".encode("utf-8")).hexdigest()


def _text_ev(fragment: str, *, source_type: str = "text", ptr: str = "/title", part: str | None = None) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "source_type": source_type,
        "json_pointer": ptr,
        "verbatim_fragment": fragment,
        "occurrence_index": 0,
    }
    if part is not None:
        ev["part"] = part
    return ev


def _img_ev(tag: str, *, part: str = "overall", index: int = 0, bbox: list[float] | None = None) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "image_index": index,
        "image_sha256": _fake_img_sha(tag),
        "part": part,
    }
    if bbox is not None:
        ev["bbox_norm"] = bbox
    return ev


def _concept_slot(
    concept_id: str | None,
    *,
    status: str = "ok",
    text_evidences: list[dict[str, Any]] | None = None,
    image_evidences: list[dict[str, Any]] | None = None,
    rule_refs: list[str] | None = None,
    missing_reason: str | None = None,
) -> dict[str, Any]:
    slot: dict[str, Any] = {
        "status": status,
        "concept_id": concept_id,
        "text_evidences": text_evidences if text_evidences is not None else [],
        "image_evidences": image_evidences if image_evidences is not None else [],
    }
    if rule_refs is not None:
        slot["rule_refs"] = rule_refs
    if missing_reason is not None:
        slot["missing_reason"] = missing_reason
    return slot


def _multi_concept_slot(
    concept_ids: list[str],
    *,
    status: str = "ok",
    text_evidences: list[dict[str, Any]] | None = None,
    image_evidences: list[dict[str, Any]] | None = None,
    rule_refs: list[str] | None = None,
) -> dict[str, Any]:
    slot: dict[str, Any] = {
        "status": status,
        "concept_ids": concept_ids,
        "text_evidences": text_evidences if text_evidences is not None else [],
        "image_evidences": image_evidences if image_evidences is not None else [],
    }
    if rule_refs is not None:
        slot["rule_refs"] = rule_refs
    return slot


def _open_slot(
    canonical_value: str | None,
    *,
    raw_value: str | None = None,
    open_rule_id: str | None = None,
    status: str = "ok",
    text_evidences: list[dict[str, Any]] | None = None,
    image_evidences: list[dict[str, Any]] | None = None,
    rule_refs: list[str] | None = None,
) -> dict[str, Any]:
    slot: dict[str, Any] = {
        "status": status,
        "raw_value": raw_value if raw_value is not None else canonical_value,
        "canonical_value": canonical_value,
        "open_rule_id": open_rule_id,
        "text_evidences": text_evidences if text_evidences is not None else [],
        "image_evidences": image_evidences if image_evidences is not None else [],
    }
    if rule_refs is not None:
        slot["rule_refs"] = rule_refs
    return slot


def _truth_v3_record(
    rec_id: str,
    cat_cid: str,
    *,
    dataset_name: str = "xbiao_watch_products",
    is_hard_negative: bool = False,
    hard_negative_stratum: str | None = None,
    attributes: dict[str, Any] | None = None,
    cat_fragment: str = "腕表",
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "schema_version": "3.0.0",
        "record_id": rec_id,
        "dataset_name": dataset_name,
        "is_hard_negative": is_hard_negative,
        "hard_negative_stratum": hard_negative_stratum,
        "category": _concept_slot(cat_cid, text_evidences=[_text_ev(cat_fragment)]),
        "attributes": attributes if attributes is not None else {},
    }
    return rec


def _gold_rec(
    rid: str,
    cat_id: str,
    *,
    role: str = "positive",
    attrs: dict[str, GoldSlot] | None = None,
    lexicon_version: str = "3.0.0",
) -> GoldRecord:
    return GoldRecord(
        record_id=rid,
        role=role,
        stratum=cat_id,
        category_concept_id=cat_id,
        attributes=attrs or {},
        lexicon_version=lexicon_version,
        is_hard_negative=(role == "hard_negative"),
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
    """Independent brute-force oracle for A6 wrong-merge count and A7 (split_pairs, total_pairs)."""
    grp_concepts: dict[tuple[str, str], set[str]] = {}
    concept_obs: dict[tuple[str, str], dict[str, set[str]]] = {}

    for rid, attr, cid, gid in scalar_members:
        grp_concepts.setdefault((attr, gid), set()).add(cid)
        concept_obs.setdefault((attr, cid), {}).setdefault(rid, set()).add(gid)

    for rid, attr, cid, gid, in_gold in mv_members:
        grp_concepts.setdefault((attr, gid), set()).add(cid)
        if in_gold:
            concept_obs.setdefault((attr, cid), {}).setdefault(rid, set()).add(gid)

    wrong_merges = sum(1 for cs in grp_concepts.values() if len(cs) >= 2)
    total_pairs = 0
    split_pairs = 0
    for item_groups in concept_obs.values():
        mlist = sorted(item_groups.items())
        for (_r1, g1), (_r2, g2) in combinations(mlist, 2):
            total_pairs += 1
            if not (len(g1) == 1 and len(g2) == 1 and g1 == g2):
                split_pairs += 1
    return wrong_merges, split_pairs, total_pairs


class TestAttrEvalUnitAndRegression(unittest.TestCase):
    """Deterministic unit & regression tests covering official v3 bundle + retained synthetic fixture."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = _load_fixture_lexicon()
        cls.official = _load_official_lexicon()

    # 1. Official v3 bundle loading, manifest SHA-256 verification, and tamper rejection
    def test_official_v3_bundle_manifest_and_tamper_rejection(self) -> None:
        manifest = json.loads((OFFICIAL_VOCAB_DIR / "manifest.json").read_text(encoding="utf-8"))
        lex_from_file = load_lexicon(OFFICIAL_CONCEPTS_PATH, verify_sha256=True)
        lex_from_dir = load_lexicon(OFFICIAL_VOCAB_DIR, verify_sha256=True)
        self.assertEqual(lex_from_file.lexicon_format, "official-v3-bundle")
        self.assertEqual(lex_from_dir.lexicon_format, "official-v3-bundle")
        self.assertTrue(lex_from_file.manifest_verified)
        self.assertEqual(lex_from_file.lexicon_version, manifest["version"])
        self.assertTrue(lex_from_file.lexicon_version.startswith("3."))
        self.assertEqual(lex_from_file.normalization_version, "R9.1")
        self.assertEqual(len(lex_from_file.concepts), manifest["total_concepts"])
        self.assertEqual(len(lex_from_file.hierarchy_edges), manifest["total_hierarchy_edges"])
        self.assertEqual(len(lex_from_file.open_value_rules), manifest["total_open_attributes"])
        self.assertEqual(len(lex_from_file.rule_registry), manifest["total_rules"])
        self.assertEqual(len(lex_from_file.hard_param_attrs), 8)
        self.assertEqual(len(lex_from_file.file_sha256s), len(manifest["files"]))
        self.assertEqual(lex_from_file.warnings, ())

        # Verify tampering with concepts.json or test_vectors or removing manifest fails validation
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td) / "v3"
            shutil.copytree(OFFICIAL_VOCAB_DIR, td_p)

            # Tamper concepts.json (append newline) -> SHA-256 mismatch
            c_path = td_p / "concepts.json"
            orig_bytes = c_path.read_bytes()
            c_path.write_bytes(orig_bytes + b"\n")
            with self.assertRaises(LexiconValidationError):
                load_lexicon(c_path, verify_sha256=True)
            # Restored bytes pass again
            c_path.write_bytes(orig_bytes)
            load_lexicon(c_path, verify_sha256=True)

            # Tamper normalization_and_rules.json test_vector -> fails even with verify_sha256=False
            r_path = td_p / "normalization_and_rules.json"
            rules_obj = json.loads(r_path.read_text(encoding="utf-8"))
            rules_obj["normalization_algorithm"]["test_vectors"][0]["expected_equal"] = False
            r_path.write_text(json.dumps(rules_obj, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(LexiconValidationError):
                load_lexicon(c_path, verify_sha256=False)

            # Missing manifest.json when verify_sha256=True -> fails
            (td_p / "manifest.json").unlink()
            with self.assertRaises(LexiconValidationError):
                load_lexicon(c_path, verify_sha256=True)

    # 2. Official R9.1 normalization parameters, test vectors, ® stripping, and model_code boundary
    def test_official_r91_normalization_and_model_code_preservation(self) -> None:
        cfg = self.official.norm_config
        for tv in cfg.test_vectors:
            self.assertEqual(
                normalize_format(tv["a"], config=cfg) == normalize_format(tv["b"], config=cfg),
                tv["expected_equal"],
                msg=f"Official R9.1 vector failed: {tv}",
            )

        variants = [
            "Orbit™Line",
            "Orbit ™ Line",
            "OrbitTMLine",
            "Orbit ＴＭ Line",
            "Orbit\u200b™\u3000Line",
            "ORBIT tm LINE",
        ]
        self.assertEqual({normalize_format(v, config=cfg) for v in variants}, {"orbittmline"})

        cn_variants = ["中文™Line", "中文 TM Line", "中文TMLine", "中文 ™ Line", "中文 ＴＭ Line"]
        self.assertEqual({normalize_format(v, config=cfg) for v in cn_variants}, {"中文tmline"})

        # R9.1 strips ® and maps × -> * while keeping U+2010 hyphen outside punct_map intact
        self.assertEqual(normalize_format("1837®", config=cfg), "1837")
        self.assertEqual(normalize_format("The Tiffany® Setting", config=cfg), "the tiffany setting")
        self.assertEqual(normalize_format("32.5 × 24", config=cfg), "32.5*24")
        self.assertEqual(normalize_format("Super‐B Flyback", config=cfg), "super‐b flyback")

        # Must preserve 3ATM, HTM 100, and English word spaces
        self.assertEqual(normalize_format("3ATM Waterproof", config=cfg), "3atm waterproof")
        self.assertEqual(normalize_format("HTM 100", config=cfg), "htm 100")
        self.assertNotEqual(normalize_format("New Wave", config=cfg), normalize_format("NewWave", config=cfg))
        self.assertEqual(normalize_format("New Wave", config=cfg), "new wave")

        # model_code MUST NOT swallow space-separated standalone ASCII TM segments
        self.assertEqual(normalize_format("AB 12 TM 34", attr_code="model_code", config=cfg), "ab 12 tm 34")
        self.assertNotEqual(
            normalize_format("AB 12 TM 34", attr_code="model_code", config=cfg),
            normalize_format("AB 12TM34", attr_code="model_code", config=cfg),
        )
        self.assertEqual(normalize_format("AB 12 ™ 34", attr_code="model_code", config=cfg), "ab 12tm34")
        p1 = parse_open_value("model_code", "AB 12 TM 34 F", norm_config=cfg, open_rules=self.official.open_value_rules)
        p2 = parse_open_value("model_code", "AB 12 TM 34", norm_config=cfg, open_rules=self.official.open_value_rules)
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

    # 3. Official open_value_rules.json parser coverage across all 10 open attributes
    def test_official_open_value_rules_all_ten_attributes(self) -> None:
        cfg = self.official.norm_config
        rules = self.official.open_value_rules

        def p(attr: str, val: str):
            return parse_open_value(attr, val, norm_config=cfg, open_rules=rules)

        # model_code
        self.assertEqual(p("model_code", "126610LN-0001").canonical_value, "126610ln-0001")
        self.assertEqual(p("model_code", "AS1160 B04852 94305 F").canonical_value, "as1160 b04852 94305")
        self.assertFalse(p("model_code", "经典款").ok)
        self.assertFalse(p("model_code", "0.00").ok)

        # movement_model
        self.assertEqual(p("movement_model", "Cal.3235").canonical_value, "3235")
        self.assertEqual(p("movement_model", "Calibre 3235").canonical_value, "3235")
        self.assertEqual(p("movement_model", "机芯型号: 3235").canonical_value, "3235")
        self.assertEqual(p("movement_model", "CALC99").canonical_value, "calc99")
        self.assertFalse(p("movement_model", "自动机械").ok)

        # case_diameter_mm & case_thickness_mm
        self.assertEqual(p("case_diameter_mm", "40.0 毫米").canonical_value, "40mm")
        self.assertEqual(p("case_diameter_mm", "32.5x24.0mm").canonical_value, "32.5*24mm")
        self.assertNotEqual(
            p("case_diameter_mm", "32.5*24mm").canonical_value,
            p("case_diameter_mm", "24*32.5mm").canonical_value,
        )
        self.assertFalse(p("case_diameter_mm", "40").ok)
        self.assertEqual(p("case_thickness_mm", "11.80 毫米").canonical_value, "11.8mm")
        self.assertFalse(p("case_thickness_mm", "11.8").ok)

        # water_resistance
        self.assertEqual(p("water_resistance", "30米").canonical_value, "30m")
        self.assertEqual(p("water_resistance", "3 ATM").canonical_value, "3atm")
        self.assertEqual(p("water_resistance", "5 bar").canonical_value, "5bar")
        self.assertFalse(p("water_resistance", "30").ok)

        # power_reserve (preserves 日 / 天 granularity per open_value_rules.json!)
        self.assertEqual(p("power_reserve", "60小时").canonical_value, "60h")
        self.assertEqual(p("power_reserve", "70 hrs").canonical_value, "70h")
        self.assertEqual(p("power_reserve", "3日").canonical_value, "3日")
        self.assertEqual(p("power_reserve", "3天").canonical_value, "3天")
        self.assertNotEqual(p("power_reserve", "3日").canonical_value, p("power_reserve", "72h").canonical_value)
        self.assertFalse(p("power_reserve", "60").ok)

        # dimensions_cm (order preserved, bare number rejected, 寸 & 英寸 kept per open_value_rules.json)
        self.assertEqual(p("dimensions_cm", "25.0×14.0×9.0 厘米").canonical_value, "25*14*9cm")
        self.assertEqual(p("dimensions_cm", "26x17cm").canonical_value, "26*17cm")
        self.assertEqual(p("dimensions_cm", "26寸").canonical_value, "26寸")
        self.assertEqual(p("dimensions_cm", "26 英寸").canonical_value, "26英寸")
        self.assertFalse(p("dimensions_cm", "25*14").ok)
        self.assertFalse(p("dimensions_cm", "底长30").ok)

        # season_year (supports 2024年, FW25, 25FW, 25C, 25P, 25S, SC24, AR24, PF25, AW24)
        self.assertEqual(p("season_year", "2024年").canonical_value, "2024")
        self.assertEqual(p("season_year", "FW25").canonical_value, "fw25")
        self.assertEqual(p("season_year", "25FW").canonical_value, "fw25")
        self.assertEqual(p("season_year", "25C").canonical_value, "25c")
        self.assertEqual(p("season_year", "SC24").canonical_value, "sc24")
        self.assertFalse(p("season_year", "芯片款").ok)

        # season (supports FW25, 2025春夏, 25秋冬, 早春, 早秋, 冬季 == 冬)
        self.assertEqual(p("season", "FW25").canonical_value, "fw25")
        self.assertEqual(p("season", "2025春夏").canonical_value, "2025春夏")
        self.assertEqual(p("season", "早春").canonical_value, "早春")
        self.assertEqual(p("season", "冬").canonical_value, p("season", "冬季").canonical_value)
        self.assertFalse(p("season", "四季").ok)

        # ring_or_size (12 == 12号 == 12码 != 12cm; 45 cm == 45cm; 16英寸 == 16in; 均码 == F)
        self.assertEqual(p("ring_or_size", "12").canonical_value, "12号")
        self.assertEqual(p("ring_or_size", "12号").canonical_value, "12号")
        self.assertEqual(p("ring_or_size", "12码").canonical_value, "12号")
        self.assertEqual(p("ring_or_size", "45 cm").canonical_value, "45cm")
        self.assertEqual(p("ring_or_size", "45.0厘米").canonical_value, "45cm")
        self.assertNotEqual(p("ring_or_size", "45cm").canonical_value, p("ring_or_size", "45").canonical_value)
        self.assertEqual(p("ring_or_size", "16英寸").canonical_value, p("ring_or_size", "16in").canonical_value)
        self.assertEqual(p("ring_or_size", "16寸").canonical_value, "16寸")
        self.assertEqual(p("ring_or_size", "均码").canonical_value, p("ring_or_size", "F").canonical_value)
        self.assertFalse(p("ring_or_size", "0").ok)

    # 4. Official concepts.json series scoping, hierarchy upward collapse, and hardware_color mapping
    def test_official_v3_series_scoping_hierarchy_and_hardware_color(self) -> None:
        off = self.official

        # Unique global series (export_global_key=True): works with owning brand or brand=None, fails wrong brand
        r_no_b = off.lookup("series", "1815", category="腕表", brand_concept_id=None)
        r_own_b = off.lookup("series", "1815", category="腕表", brand_concept_id="brand_a_lange_sohne")
        r_bad_b = off.lookup("series", "1815", category="腕表", brand_concept_id="brand_rolex")
        self.assertTrue(r_no_b.matched and r_own_b.matched)
        self.assertEqual(r_no_b.concept_id, "series_a_lange_sohne_1815")
        self.assertEqual(r_own_b.concept_id, "series_a_lange_sohne_1815")
        self.assertFalse(r_bad_b.matched)
        self.assertEqual(r_bad_b.reason, "scope_mismatch")

        # Brand-required colliding series (requires_brand_scope=True)
        r_tb_none = off.lookup("series", "Tourbillon", category="腕表", brand_concept_id=None)
        r_tb_al = off.lookup("series", "Tourbillon", category="腕表", brand_concept_id="brand_a_lange_sohne")
        self.assertFalse(r_tb_none.matched)
        self.assertEqual(r_tb_none.reason, "ambiguous_brand_required")
        self.assertTrue(r_tb_al.matched)
        self.assertEqual(r_tb_al.concept_id, "series_a_lange_sohne_tourbillon")

        # Synonym-colliding series ("饭盒包") MUST require brand scope when brand=None
        r_fh_none = off.lookup("series", "饭盒包", category="箱包", brand_concept_id=None)
        r_fh_h = off.lookup("series", "饭盒包", category="箱包", brand_concept_id="brand_hermes")
        r_fh_l = off.lookup("series", "饭盒包", category="箱包", brand_concept_id="brand_loewe")
        self.assertFalse(r_fh_none.matched)
        self.assertEqual(r_fh_none.reason, "ambiguous_brand_required")
        self.assertEqual(r_fh_h.concept_id, "series_hermes_bride_a_brac")
        self.assertEqual(r_fh_l.concept_id, "series_loewe_cubi")

        # R6.4 restored Signature concepts & restricted Chinese synonyms require brand scope
        self.assertEqual(off.lookup("series", "Signature", category="箱包", brand_concept_id=None).reason, "ambiguous_brand_required")
        self.assertEqual(off.lookup("series", "Signature", category="箱包", brand_concept_id="brand_gucci").concept_id, "series_gucci_signature")
        self.assertEqual(off.lookup("series", "Signature", category="箱包", brand_concept_id="brand_coach").concept_id, "series_coach_signature")
        self.assertEqual(off.lookup("series", "经典", category="腕表", brand_concept_id=None).reason, "ambiguous_brand_required")
        self.assertEqual(off.lookup("series", "经典系列", category="腕表", brand_concept_id="brand_tissot").concept_id, "series_tissot_t_classic")
        self.assertEqual(off.lookup("series", "经典系列", category="腕表", brand_concept_id="brand_breguet").concept_id, "series_breguet_classique")
        self.assertEqual(off.lookup("series", "经典系列", category="腕表", brand_concept_id="brand_blancpain").concept_id, "series_blancpain_villeret")
        self.assertEqual(off.lookup("series", "经典", category="腕表", brand_concept_id="brand_chopard").concept_id, "series_chopard_classic经典")
        self.assertEqual(off.lookup("series", "运动", category="腕表", brand_concept_id=None).reason, "ambiguous_brand_required")
        self.assertEqual(off.lookup("series", "运动系列", category="腕表", brand_concept_id="brand_tissot").concept_id, "series_tissot_t_sport")
        self.assertEqual(off.lookup("series", "时尚", category="腕表", brand_concept_id=None).reason, "ambiguous_brand_required")
        self.assertEqual(off.lookup("series", "时尚系列", category="腕表", brand_concept_id="brand_tissot").concept_id, "series_tissot_t_trend")
        # R6.3 generic terms (Logo, Classic, Essentials) remain removed
        self.assertNotIn("series_balenciaga_logo", off.concepts)
        self.assertNotIn("series_mikimoto_classic", off.concepts)
        self.assertNotIn("series_armani_travel_essentials", off.concepts)

        # Hardware color maps via maps_to_color_concept_id to color_* while keeping hw_none distinct
        self.assertEqual(off.lookup("hardware_color", "浅金扣", category="箱包").concept_id, "color_gold")
        self.assertEqual(off.lookup("hardware_color", "浅金扣", category="箱包").raw_concept_id, "hw_gold")
        self.assertEqual(off.lookup("hardware_color", "钯金", category="箱包").concept_id, "color_silver")
        self.assertEqual(off.lookup("hardware_color", "枪灰", category="箱包").concept_id, "color_gray")
        self.assertEqual(off.lookup("hardware_color", "玫瑰金扣", category="箱包").concept_id, "color_rose_gold")
        self.assertEqual(off.lookup("hardware_color", "黑扣", category="箱包").concept_id, "color_black")
        self.assertEqual(off.lookup("hardware_color", "双色五金", category="箱包").concept_id, "color_multicolor")
        self.assertEqual(off.lookup("hardware_color", "无五金", category="箱包").concept_id, "hw_none")

        # Both hw_gold AND color_gold in truth_schema_v3 match prediction "浅金扣"!
        g_hw = validate_gold_record(
            _truth_v3_record(
                _rec_id(1),
                "cat_bag",
                dataset_name="lxa_market_products",
                cat_fragment="箱包",
                attributes={"hardware_color": _concept_slot("hw_gold", text_evidences=[_text_ev("浅金扣")])},
            ),
            lexicon=off,
        )
        g_col = validate_gold_record(
            _truth_v3_record(
                _rec_id(2),
                "cat_bag",
                dataset_name="lxa_market_products",
                cat_fragment="箱包",
                attributes={"hardware_color": _concept_slot("color_gold", text_evidences=[_text_ev("金色五金")])},
            ),
            lexicon=off,
        )
        preds_hw = {
            _rec_id(1): _pred_rec(_rec_id(1), "箱包", attrs={"hardware_color": "香槟金扣"}, lexicon=off),
            _rec_id(2): _pred_rec(_rec_id(2), "箱包", attrs={"hardware_color": "浅金扣"}, lexicon=off),
        }
        a2_hw, _, _ = score_a2_a3_a5([g_hw, g_col], preds_hw, off, min_support=1)
        self.assertEqual(a2_hw["cells"]["箱包.hardware_color"]["correct"], 2)

        # Official hierarchy upward collapse on scalar AND multi-value `functions`
        g_hier = validate_gold_record(
            _truth_v3_record(
                _rec_id(3),
                "cat_watch",
                attributes={
                    "case_material": _concept_slot("mat_316l_steel", text_evidences=[_text_ev("316L精钢")]),
                    "functions": _multi_concept_slot(["func_flyback"], text_evidences=[_text_ev("飞返计时")]),
                },
            ),
            lexicon=off,
        )
        p_hier = {
            _rec_id(3): _pred_rec(
                _rec_id(3),
                "腕表",
                attrs={"case_material": "精钢", "functions": ["计时"]},
                lexicon=off,
            )
        }
        a2_h, _, _ = score_a2_a3_a5([g_hier], p_hier, off, min_support=1)
        self.assertEqual(a2_h["cells"]["腕表.case_material"]["correct"], 0)
        self.assertEqual(a2_h["cells"]["腕表.case_material"]["upward_collapse_errors"], 1)
        self.assertEqual(a2_h["cells"]["腕表.functions"]["correct"], 0)
        self.assertEqual(a2_h["cells"]["腕表.functions"]["upward_collapse_errors"], 1)

    # 5. Strict truth_schema_v3.json validation & legacy format rejection
    def test_truth_schema_v3_strict_validation_and_legacy_rejection(self) -> None:
        off = self.official
        valid_rec = _truth_v3_record(
            _rec_id(0xABCD0001),
            "cat_watch",
            dataset_name="xbiao_watch_products",
            is_hard_negative=False,
            hard_negative_stratum=None,
            attributes={
                "brand": _concept_slot(
                    "brand_rolex",
                    text_evidences=[{**_text_ev("劳力士", source_type="structured", ptr="/brand_name"), "span_codepoints": [0, 3]}],
                    rule_refs=["R9.4"],
                ),
                "case_diameter_mm": _open_slot(
                    "40mm",
                    raw_value="40.0毫米",
                    open_rule_id="case_diameter_mm",
                    text_evidences=[_text_ev("40.0毫米")],
                    rule_refs=["R7.1", "R7.2"],
                ),
                "dial_color": _concept_slot(
                    "color_black",
                    image_evidences=[_img_ev("w1", part="dial", bbox=[0.1, 0.1, 0.8, 0.8])],
                    rule_refs=["R2.2", "R5.1"],
                ),
                "strap_material": _concept_slot(
                    None,
                    status="无法判定",
                    image_evidences=[
                        {**_img_ev("w1s", part="strap", bbox=[0.2, 0.4, 0.7, 0.9]), "is_disputed_visual": True}
                    ],
                ),
                "functions": _multi_concept_slot(
                    ["func_date", "func_chronograph"],
                    text_evidences=[_text_ev("日期显示/计时")],
                    rule_refs=["R8.1"],
                ),
                "power_reserve": _open_slot(None, raw_value=None, open_rule_id=None, status="MISSING"),
            },
        )
        valid_rec["annotation_meta"] = {"annotator": "synthetic", "annotated_at": "2026-12-12T00:00:00Z", "notes": "ok"}

        parsed = validate_gold_record(valid_rec, lexicon=off)
        self.assertEqual(parsed.category_concept_id, "cat_watch")
        self.assertEqual(parsed.attributes["case_diameter_mm"].concept_id, "open:case_diameter_mm:40mm")
        self.assertEqual(parsed.attributes["dial_color"].evidence_type, "visual")
        self.assertEqual(parsed.attributes["brand"].evidence_type, "structured")
        self.assertEqual(parsed.attributes["strap_material"].status, "unverifiable")
        self.assertEqual(parsed.attributes["power_reserve"].status, "MISSING")

        # Reject legacy v1/v2 fields at root and slot levels
        for bad_rec_key in ("acceptable_categories", "item_synonyms", "synonyms", "gold_value", "role", "category_concept_id"):
            bad = deepcopy(valid_rec)
            bad[bad_rec_key] = ["legacy"]
            with self.assertRaises(SchemaValidationError, msg=f"Should reject root key {bad_rec_key}"):
                validate_gold_record(bad, lexicon=off)

        for bad_slot_key in ("gold_value", "acceptable_values", "item_synonyms", "evidence_type", "evidences"):
            bad = deepcopy(valid_rec)
            bad["attributes"]["brand"][bad_slot_key] = ["legacy"]
            with self.assertRaises(SchemaValidationError, msg=f"Should reject slot key {bad_slot_key}"):
                validate_gold_record(bad, lexicon=off)

        # Reject old pre-release synthetic gold format ("attr-gold-v3")
        old_synth = {
            "schema_version": "attr-gold-v3",
            "lexicon_version": "3.0.0-synthetic",
            "record_id": "g1",
            "role": "positive",
            "category_concept_id": "cat:watch",
            "attributes": {
                "case_material": {"status": "value", "concept_id": "material:316l_steel", "evidence_type": "text"}
            },
        }
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(old_synth, lexicon=self.lex)

        # Reject bad record_id, dataset_name, non-bool is_hard_negative, bad status, bad json_pointer, bad image_sha256
        bad_cases: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
            ("bad_record_id", lambda r: r.__setitem__("record_id", "g123")),
            ("bad_dataset", lambda r: r.__setitem__("dataset_name", "unknown_table")),
            ("non_bool_hn", lambda r: r.__setitem__("is_hard_negative", 1)),
            ("bad_schema_ver", lambda r: r.__setitem__("schema_version", "2.0.0")),
            ("bad_status", lambda r: r["attributes"]["brand"].__setitem__("status", "value")),
            ("bad_ptr", lambda r: r["attributes"]["brand"]["text_evidences"][0].__setitem__("json_pointer", "title")),
            ("empty_frag", lambda r: r["attributes"]["brand"]["text_evidences"][0].__setitem__("verbatim_fragment", "")),
            ("bad_sha", lambda r: r["attributes"]["dial_color"]["image_evidences"][0].__setitem__("image_sha256", "xyz")),
            ("bad_part", lambda r: r["attributes"]["dial_color"]["image_evidences"][0].__setitem__("part", "unknown")),
            ("bad_bbox", lambda r: r["attributes"]["dial_color"]["image_evidences"][0].__setitem__("bbox_norm", [0.1, 1.5, 0.2, 0.3])),
            ("vision_on_text_only", lambda r: r["attributes"]["brand"].__setitem__("image_evidences", [_img_ev("bad", part="case")])),
            ("concept_id_on_open", lambda r: r["attributes"]["case_diameter_mm"].__setitem__("concept_id", "40mm")),
            ("invalid_open_val", lambda r: r["attributes"]["case_diameter_mm"].__setitem__("canonical_value", "40")),
            ("wrong_attr_concept", lambda r: r["attributes"]["brand"].__setitem__("concept_id", "color_black")),
            ("extra_root_key", lambda r: r.__setitem__("unexpected_extra", True)),
        ]
        for label, mut in bad_cases:
            bad = deepcopy(valid_rec)
            mut(bad)
            with self.assertRaises(SchemaValidationError, msg=f"Case {label} must raise SchemaValidationError"):
                validate_gold_record(bad, lexicon=off)

    # 6. Synthetic fixture validation (retained for unit tests)
    def test_synthetic_fixture_validation_rejects_conflicts_and_cycles(self) -> None:
        raw = json.loads(FIXTURE_LEXICON_PATH.read_text(encoding="utf-8"))

        bad_cycle = deepcopy(raw)
        for c in bad_cycle["concepts"]:
            if c["concept_id"] == "material:leather":
                c["parent_concept_id"] = "material:calfskin"
        bad_cycle["content_sha256"] = compute_lexicon_content_sha256(bad_cycle)
        with self.assertRaises(LexiconValidationError):
            ConceptLexicon(bad_cycle)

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

    def test_synthetic_fixture_series_scoping_and_clean_series_rule(self) -> None:
        r_no_brand = self.lex.lookup("series", "星云系列", category="腕表", brand_concept_id=None)
        self.assertTrue(r_no_brand.matched)
        self.assertEqual(r_no_brand.concept_id, "series:starshore:xingyun")

        r_other_brand = self.lex.lookup("series", "星云", category="腕表", brand_concept_id="brand:moonbay")
        self.assertFalse(r_other_brand.matched)
        self.assertEqual(r_other_brand.reason, "scope_mismatch")

        r_coll_no_brand = self.lex.lookup("series", "月舟", category="腕表", brand_concept_id=None)
        self.assertFalse(r_coll_no_brand.matched)
        self.assertEqual(r_coll_no_brand.reason, "ambiguous_brand_required")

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
        preds = {"s1": _pred_rec("s1", "腕表", attrs={"brand": "MISSING", "series": "月舟"}, lexicon=self.lex)}
        a2, a3, _ = score_a2_a3_a5(gold, preds, self.lex, min_support=1)
        self.assertEqual(a2["cells"]["腕表.series"]["correct"], 1)
        self.assertEqual(a3["cells"]["腕表.series"]["correct"], 1)

        # Public source cleaning helper (R6.1–R6.3)
        self.assertEqual(
            clean_series_source_value(
                "星岸 月舟系列", own_brand_names=["星岸", "Starshore"], category_terms=["腕表", "单肩包"]
            ),
            "月舟",
        )
        self.assertEqual(
            clean_series_source_value("单肩包/星云-废弃", category_terms=["单肩包", "手镯"]),
            "星云",
        )
        self.assertEqual(clean_series_source_value("Starlight", own_brand_names=["Star"]), "Starlight")
        self.assertIsNone(clean_series_source_value("腰带", category_terms=["腰带", "围巾"]))

    def test_synthetic_fixture_hardware_color_and_dial_craft(self) -> None:
        self.assertEqual(self.lex.lookup("hardware_color", "浅金色五金", category="箱包").concept_id, "color:gold")
        self.assertEqual(self.lex.lookup("hardware_color", "枪灰色五金", category="箱包").concept_id, "color:grey")
        self.assertEqual(self.lex.lookup("color", "银灰", category="箱包").concept_id, "color:grey")
        self.assertEqual(self.lex.lookup("dial_color", "镂空盘", category="腕表").concept_id, "dial_craft:skeleton")
        self.assertFalse(self.lex.lookup("color", "镂空", category="箱包").matched)

    # 7. Exact A1 float tolerance & mixed hard-negative cases
    def test_a1_exact_2pct_and_other_no_extra_gate(self) -> None:
        self.assertTrue(compare_float_rate(1.0 - 49 / 50, "<=", 0.02))
        self.assertTrue(check_rate_gate(1, 50, "<=", 2, 100))
        self.assertFalse(check_rate_gate(2, 50, "<=", 2, 100))

        gold_100 = [_gold_rec(f"p{i}", "cat_watch", role="positive") for i in range(50)] + [
            _gold_rec(f"h{i}", "cat_non_target", role="hard_negative") for i in range(50)
        ]
        preds_1 = {f"p{i}": _pred_rec(f"p{i}", "腕表") for i in range(50)}
        for i in range(50):
            if i == 0:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "腕表")
            elif i == 1:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "其他")
            else:
                preds_1[f"h{i}"] = _pred_rec(f"h{i}", "非主品类")

        r1 = score_a1(gold_100, preds_1, self.official)
        self.assertEqual(r1["status"], "pass")
        self.assertEqual(r1["overall"]["correct"], 98)
        self.assertEqual(r1["hard_negative_false_target"]["false_target_count"], 1)

        preds_2 = dict(preds_1)
        preds_2["h1"] = _pred_rec("h1", "箱包")
        r2 = score_a1(gold_100, preds_2, self.official)
        self.assertEqual(r2["status"], "fail")
        self.assertEqual(r2["hard_negative_false_target"]["false_target_count"], 2)

        gold_200 = [_gold_rec(f"p{i}", "cat_bag", role="positive") for i in range(160)] + [
            _gold_rec(f"h{i}", "cat_non_target", role="hard_negative") for i in range(40)
        ]
        preds_3 = {f"p{i}": _pred_rec(f"p{i}", "箱包") for i in range(160)}
        for i in range(40):
            preds_3[f"h{i}"] = _pred_rec(f"h{i}", "其他" if i < 2 else "非主品类")
        r3 = score_a1(gold_200, preds_3, self.official)
        self.assertEqual(r3["status"], "pass")
        self.assertEqual(r3["diagnostics"]["hn_other_count"], 2)

    # 8. OOV across 2 items -> both wrong, both in same pending review bucket
    def test_oov_across_two_items_scored_wrong_and_pending_review(self) -> None:
        gold = [
            _gold_rec("o1", "cat_bag", attrs={"material": GoldSlot("value", concept_id="mat_calfskin", evidence_type="text")}),
            _gold_rec("o2", "cat_bag", attrs={"material": GoldSlot("value", concept_id="mat_calfskin", evidence_type="text")}),
        ]
        preds = {
            "o1": _pred_rec("o1", "箱包", attrs={"material": "合成虚构新皮料"}),
            "o2": _pred_rec("o2", "箱包", attrs={"material": "合成虚构新皮料"}),
        }
        rep = evaluate_suite(lexicon=self.official, gold_records=gold, predictions=preds, min_support=2)
        self.assertEqual(rep["metrics"]["A2"]["cells"]["箱包.material"]["correct"], 0)
        self.assertEqual(rep["metrics"]["A2"]["cells"]["箱包.material"]["answered"], 2)
        pending = [p for p in rep["pending_review"] if p["attr_code"] == "material"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["count"], 2)
        self.assertEqual(pending[0]["reason"], "oov")
        self.assertEqual(pending[0]["lexicon_version"], self.official.lexicon_version)

    # 9. Multi-value 3-state handling in A6/A7 + SQLite round-trip
    def test_multivalue_three_state_a6_a7_and_sqlite_roundtrip(self) -> None:
        off = self.official
        gold = [
            _gold_rec("m1", "cat_watch", attrs={"functions": GoldSlot("value", concept_ids=("func_date", "func_chronograph"), evidence_type="text")}),
            _gold_rec("m2", "cat_watch", attrs={"functions": GoldSlot("value", concept_ids=("func_date",), evidence_type="text")}),
        ]
        preds_clean = {
            "m1": _pred_rec(
                "m1",
                "腕表",
                attrs={"functions": ["日期显示", "计时", "未知功能X"]},
                groups={"functions": ["g_date", "g_chrono", "g_oov"]},
                lexicon=off,
            ),
            "m2": _pred_rec(
                "m2",
                "腕表",
                attrs={"functions": ["日历", "夜光"]},
                groups={"functions": ["g_date", "g_lume"]},
                lexicon=off,
            ),
        }
        a6, a7 = score_a6_a7(gold, preds_clean, off)
        self.assertEqual(a6["status"], "pass")
        self.assertEqual(a6["wrong_merge_groups"], 0)
        self.assertEqual(a6["diagnostics"]["extra_lexicon_grouped_members"], 1)
        self.assertEqual(a6["diagnostics"]["oov_grouped_members"], 1)
        self.assertEqual(a7["total_synonym_pairs"], 1)
        self.assertEqual(a7["split_pairs"], 0)

        preds_bad_extra = {
            "m1": preds_clean["m1"],
            "m2": _pred_rec(
                "m2",
                "腕表",
                attrs={"functions": ["日历", "夜光"]},
                groups={"functions": ["g_date", "g_date"]},
                lexicon=off,
            ),
        }
        a6_bad, _ = score_a6_a7(gold, preds_bad_extra, off)
        self.assertEqual(a6_bad["status"], "fail")
        self.assertEqual(a6_bad["wrong_merge_groups"], 1)
        self.assertIn("func_lume", a6_bad["wrong_merge_details"][0]["true_concepts"])
        self.assertIn("func_date", a6_bad["wrong_merge_details"][0]["true_concepts"])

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
            preds_rt = {r["record_id"]: validate_prediction_record(r, lexicon=off) for r in exported}
            self.assertEqual(preds_rt["m1"].groups["functions"], ["g_date", "g_chrono"])
            self.assertEqual(preds_rt["m2"].groups["functions"], {"日历": "g_date"})
            a6_rt, a7_rt = score_a6_a7(gold, preds_rt, off)
            self.assertEqual(a6_rt["status"], "pass")
            self.assertEqual(a7_rt["split_pairs"], 0)

    # 10. A10 SQLite -> adapter -> score full chain
    def test_a10_full_sqlite_to_score_edge_cases(self) -> None:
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

        snap_0n = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("g0n", "color", "active", 0, True, ["i1", "i2"], True, 2, True),),
        )
        self.assertEqual(score_a10(snap_0n)["status"], "fail")

        snap_n0 = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gn0", "color", "active", 3, True, [], True, 0, True),),
        )
        self.assertEqual(score_a10(snap_n0)["status"], "fail")

        snap_null = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gnull", "color", "active", None, True, ["i1"], True, 1, True),),
        )
        self.assertEqual(score_a10(snap_null)["incomplete_groups"], 1)

        snap_conf = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("gconf", "color", "active", 2, True, [], True, 2, True),),
        )
        self.assertEqual(score_a10(snap_conf)["material_conflict_groups"], 1)

        snap_miss = LedgerSnapshot(
            recorded_source="pi_attr_groups.hit_count",
            actual_source="pi_item_observations_join_aliases",
            groups=(LedgerGroupRecord("g1", "color", "active", 1, True, ["i1"], True, 1, True),),
            actual_only_group_ids=("g_orphan",),
        )
        self.assertEqual(score_a10(snap_miss)["missing_groups"], 1)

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
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_ok', 'p1', 'color', 'active', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a1', 'p1', 'g_ok', 1)")
            conn.execute("INSERT INTO pi_attr_aliases VALUES ('a2', 'p1', 'g_ok', 1)")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'item_same', 'a1')")
            conn.execute("INSERT INTO pi_item_observations VALUES ('p1', 'item_same', 'a2')")
            conn.execute("INSERT INTO pi_attr_groups VALUES ('g_zero', 'p1', 'color', 'active', 0)")
            conn.commit()
            conn.close()

            res_ok = score_a10(export_ledger_snapshot_from_sqlite(db_mat, profile_id="p1"))
            self.assertEqual(res_ok["status"], "pass")
            self.assertEqual(res_ok["zero_zero_groups"], 1)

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
            conn.execute("INSERT INTO pi_items VALUES ('i1', 'p1', 'r1', '{\"color\": \"g_leg\"}', 'completed')")
            conn.execute("INSERT INTO pi_items VALUES ('i2', 'p1', 'r2', '{\"color\": \"g_leg\"}', 'completed')")
            conn.commit()
            conn.close()

            snap_leg = export_ledger_snapshot_from_sqlite(db_leg, profile_id="p1")
            res_leg = score_a10(snap_leg)
            self.assertEqual(snap_leg.recorded_source, "store.list_groups.hitCount")
            self.assertEqual(res_leg["status"], "fail")
            self.assertEqual(res_leg["drift_groups"], 1)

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
            self.assertEqual(score_a10(export_ledger_snapshot_from_sqlite(db_unv, profile_id="p1"))["status"], "unverifiable")

    # 11. A11 Fault Handling & Adapter Non-Whitewashing
    def test_a11_fault_handling_and_adapter_does_not_rewrite_timeout_or_other(self) -> None:
        v4_export_path = REPO_ROOT / "product_intel" / "v4_export.py"
        spec = importlib.util.spec_from_file_location("_v4_export_stdlib", v4_export_path)
        assert spec is not None and spec.loader is not None
        v4_export_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(v4_export_mod)
        result_to_prediction_record = v4_export_mod.result_to_prediction_record

        p_timeout = result_to_prediction_record({"recordId": "f1", "status": "timeout", "category": "timeout", "attributes": {}})
        p_other = result_to_prediction_record({"recordId": "f2", "status": "other", "category": "其他", "attributes": {}})
        p_slot_to = result_to_prediction_record(
            {"recordId": "f3", "status": "ok", "category": "腕表", "attributes": {"brand": {"status": "timeout", "value": "timeout"}}}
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
            r["record_id"]: validate_prediction_record(r, lexicon=self.official)
            for r in (p_timeout, p_other, p_slot_to, p_real_fail)
        }
        res = score_a11(injections, preds)
        self.assertEqual(res["status"], "fail")
        self.assertEqual(res["marked_failed"], 1)

        good_preds = {
            "f1": _pred_rec("f1", "failed", item_status="failed"),
            "f2": _pred_rec("f2", "FAILED", item_status="FAILED"),
            "f3": _pred_rec("f3", "腕表", attrs={"brand": "FaIlEd"}),
            "f4": _pred_rec("f4", "FAILED", item_status="FAILED"),
            "f5_missing": _pred_rec("f5_missing", "FAILED", item_status="FAILED"),
        }
        self.assertEqual(score_a11(injections, good_preds)["status"], "pass")

    # 12. Forced exact boundaries, no cross-cell offsetting, A4 excludes model_code/movement_model
    def test_forced_exact_boundaries_no_offsetting_and_a4_scope(self) -> None:
        for op, tn, td, ok_pair, bad_pair in [
            (">=", 98, 100, (49, 50), (48, 50)),
            ("<=", 2, 100, (1, 50), (2, 50)),
            (">=", 95, 100, (19, 20), (18, 20)),
            (">=", 90, 100, (9, 10), (8, 10)),
            ("<=", 5, 100, (1, 20), (2, 20)),
        ]:
            self.assertTrue(check_rate_gate(ok_pair[0], ok_pair[1], op, tn, td))
            self.assertFalse(check_rate_gate(bad_pair[0], bad_pair[1], op, tn, td))

        off = self.official
        gold = [
            _gold_rec(
                f"w{i}",
                "cat_watch",
                attrs={
                    "brand": GoldSlot("value", concept_id="brand_rolex", evidence_type="text"),
                    "case_material": (
                        GoldSlot("value", concept_id="mat_316l_steel", evidence_type="text")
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
                cm = "精钢"
            preds[f"w{i}"] = _pred_rec(f"w{i}", "腕表", attrs={"brand": "劳力士", "case_material": cm})
        a2, _, _ = score_a2_a3_a5(gold, preds, off, min_support=10)
        self.assertEqual(a2["status"], "fail")
        self.assertEqual(a2["failed_cells"], ["腕表.case_material"])

        gold_a4 = [
            _gold_rec(
                "hp1",
                "cat_watch",
                attrs={
                    "model_code": GoldSlot("value", concept_id="open:model_code:126610ln-0001", evidence_type="text"),
                    "movement_model": GoldSlot("value", concept_id="open:movement_model:3235", evidence_type="text"),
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
        r_a4 = score_a4(gold_a4, preds_a4, off)
        self.assertEqual(r_a4["status"], "pass")
        self.assertEqual(r_a4["answered"], 4)
        self.assertEqual(r_a4["correct"], 4)

        with self.assertRaises(SchemaValidationError):
            validate_prediction_record(
                {
                    "record_id": "bad_mv",
                    "category": "腕表",
                    "attributes": {"functions": ["日期显示", "计时"]},
                    "groups": {"functions": ["g1"]},
                },
                lexicon=off,
            )

    # 13. JSON and Markdown share the exact same gate decision object + synthetic fixture CLI check
    def test_json_and_markdown_share_single_decision_table(self) -> None:
        gold = [_gold_rec(f"r{i}", "cat:watch") for i in range(10)]
        preds = {f"r{i}": _pred_rec(f"r{i}", "腕表") for i in range(10)}
        report = evaluate_suite(lexicon=self.lex, gold_records=gold, predictions=preds)
        md = render_markdown_report(report)
        self.assertEqual([g["metric"] for g in report["gates"]], [f"A{i}" for i in range(1, 12)])
        for g in report["gates"]:
            self.assertIn(f"| {g['metric']} | {g['threshold']} | {g['status']} |", md)

        # CLI validate-lexicon works on both synthetic fixture and official concepts.json
        self.assertEqual(cli_main(["validate-lexicon", "--lexicon", str(FIXTURE_LEXICON_PATH)]), 0)
        self.assertEqual(cli_main(["validate-lexicon", "--lexicon", str(OFFICIAL_CONCEPTS_PATH)]), 0)

    # 14. R6.3 brand-prefix stripping safeguards (all 5 classes + word boundary, positive & negative)
    def test_r63_brand_prefix_safeguards_all_five_categories(self) -> None:
        cfg = self.official.norm_config

        # Word boundary (mid-word): MUST preserve full word; positive counterexamples strip cleanly
        for raw, brands in [
            ("Diorama", ["Dior"]),
            ("Diorever", ["Dior"]),
            ("DIORODEO", ["Dior"]),
            ("Guccissima", ["Gucci"]),
            ("Diorélita", ["Dior"]),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, config=cfg),
                raw,
                msg=f"Word-boundary safeguard failed on {raw!r}",
            )
        for raw, brands, exp in [
            ("TIFFANY SOLESTE", ["Tiffany"], "SOLESTE"),
            ("PIAGET ROSE", ["Piaget"], "ROSE"),
            ("HERMES H08", ["Hermes"], "H08"),
            ("星岸牌 月舟系列", ["星岸牌", "星岸"], "月舟"),
        ]:
            self.assertEqual(clean_series_source_value(raw, own_brand_names=brands, config=cfg), exp)

        # Class 1: Empty or only brand itself remains -> do not strip, keep original
        for raw, brands, exp in [
            ("GUCCI", ["GUCCI"], "GUCCI"),
            ("GUCCI系列", ["GUCCI"], "GUCCI"),
            ("BVLGARI BVLGARI", ["BVLGARI"], "BVLGARI BVLGARI"),
            ("BVLGARI BVLGARI系列", ["BVLGARI"], "BVLGARI BVLGARI"),
            ("GUCCI GUCCI", ["GUCCI"], "GUCCI GUCCI"),
            ("DIOR DIOR", ["Dior"], "DIOR DIOR"),
            ("BVLGARI BULGARI", ["BVLGARI", "BULGARI"], "BVLGARI BULGARI"),
            ("宝格丽 BVLGARI", ["宝格丽", "BVLGARI"], "宝格丽 BVLGARI"),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, config=cfg),
                exp,
                msg=f"Class-1 empty/brand safeguard failed on {raw!r}",
            )
        # Positive counterexamples for Class 1
        self.assertEqual(clean_series_source_value("BVLGARI SERPENTI", own_brand_names=["BVLGARI"], config=cfg), "SERPENTI")
        self.assertEqual(clean_series_source_value("GUCCI MARMONT", own_brand_names=["GUCCI"], config=cfg), "MARMONT")

        # Class 2: Single character remains -> do not strip, keep original
        for raw, brands, exp in [
            ("Tiffany T", ["Tiffany"], "Tiffany T"),
            ("Tiffany T系列", ["Tiffany"], "Tiffany T"),
            ("Cartier C", ["Cartier"], "Cartier C"),
            ("星岸 龙", ["星岸"], "星岸 龙"),
            ("Tiffany T.", ["Tiffany"], "Tiffany T."),
            ("单肩包/Tiffany T-废弃", ["Tiffany"], "Tiffany T"),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, category_terms=["单肩包"], config=cfg),
                exp,
                msg=f"Class-2 single-char safeguard failed on {raw!r}",
            )
        # Positive counterexamples for Class 2
        self.assertEqual(clean_series_source_value("Tiffany T1", own_brand_names=["Tiffany"], config=cfg), "T1")
        self.assertEqual(clean_series_source_value("Tiffany Lock", own_brand_names=["Tiffany"], config=cfg), "Lock")
        self.assertEqual(clean_series_source_value("星岸 月舟", own_brand_names=["星岸"], config=cfg), "月舟")

        # Class 3: Pure digits remain -> do not strip, keep original
        for raw, brands, exp in [
            ("Dior 8", ["Dior"], "Dior 8"),
            ("Dior 8系列", ["Dior"], "Dior 8"),
            ("Dior 8腕表", ["Dior"], "Dior 8"),
            ("Gucci 100", ["Gucci"], "Gucci 100"),
            ("Tiffany 1837", ["Tiffany"], "Tiffany 1837"),
            ("TIFFANY 1837®", ["Tiffany"], "TIFFANY 1837®"),
            ("Christian Dior 1947", ["Christian Dior", "Dior"], "Christian Dior 1947"),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, category_terms=["腕表"], config=cfg),
                exp,
                msg=f"Class-3 pure-digits safeguard failed on {raw!r}",
            )
        # Positive counterexamples for Class 3 (alphanumeric code is NOT pure digits)
        self.assertEqual(clean_series_source_value("HERMES H08", own_brand_names=["Hermes"], config=cfg), "H08")
        self.assertEqual(clean_series_source_value("Dior B23", own_brand_names=["Dior"], config=cfg), "B23")
        self.assertEqual(clean_series_source_value("Chanel J12", own_brand_names=["Chanel"], config=cfg), "J12")

        # Class 4: Collaboration, preposition, or symbol connector -> do not strip, keep original
        for raw, brands, exp in [
            ("Lady Dior", ["Dior"], "Lady Dior"),
            ("Miss Dior", ["Dior"], "Miss Dior"),
            ("Clash de Cartier", ["Cartier"], "Clash de Cartier"),
            ("Adidas x Gucci", ["Gucci"], "Adidas x Gucci"),
            ("Dior x KAWS", ["Dior"], "Dior x KAWS"),
            ("DIOR X RIMOWA", ["Dior"], "DIOR X RIMOWA"),
            ("Dior × Rimowa", ["Dior"], "Dior × Rimowa"),
            ("Gucci 联名 Adidas", ["Gucci"], "Gucci 联名 Adidas"),
            ("Cartier de Lune", ["Cartier"], "Cartier de Lune"),
            ("CARTIER D'AMOUR", ["Cartier"], "CARTIER D'AMOUR"),
            ("Dior by ERL", ["Dior"], "Dior by ERL"),
            ("DIOR ET D'OPALES", ["Dior"], "DIOR ET D'OPALES"),
            ("Dior for Men", ["Dior"], "Dior for Men"),
            ("Tiffany & Co.", ["Tiffany"], "Tiffany & Co."),
            ("Dior + KAWS", ["Dior"], "Dior + KAWS"),
            ("Dior / Rimowa", ["Dior"], "Dior / Rimowa"),
            ("Dior-ID", ["Dior"], "Dior-ID"),
            ("Dior's Garden", ["Dior"], "Dior's Garden"),
            ("BVLGARI· BVLGARI", ["BVLGARI"], "BVLGARI· BVLGARI"),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, config=cfg),
                exp,
                msg=f"Class-4 collab/prep/symbol safeguard failed on {raw!r}",
            )
        # Positive counterexamples for Class 4 (not a standalone prep/collab/symbol)
        self.assertEqual(clean_series_source_value("Dior Saddle", own_brand_names=["Dior"], config=cfg), "Saddle")
        self.assertEqual(clean_series_source_value("Dior Delices", own_brand_names=["Dior"], config=cfg), "Delices")
        self.assertEqual(clean_series_source_value("Dior Xtreme", own_brand_names=["Dior"], config=cfg), "Xtreme")
        self.assertEqual(clean_series_source_value("Cartier Santos", own_brand_names=["Cartier"], config=cfg), "Santos")

        # Class 5: Only generic word remains (Logo, Classic, Signature, Essentials) -> do not strip
        for raw, brands, exp in [
            ("Gucci Logo", ["Gucci"], "Gucci Logo"),
            ("Dior Classic", ["Dior"], "Dior Classic"),
            ("Coach Signature", ["Coach"], "Coach Signature"),
            ("Dior Essentials", ["Dior"], "Dior Essentials"),
            ("DIOR ESSENTIALS系列", ["Dior"], "DIOR ESSENTIALS"),
            ("Dior Classic 手袋", ["Dior"], "Dior Classic"),
        ]:
            self.assertEqual(
                clean_series_source_value(raw, own_brand_names=brands, category_terms=["手袋"], config=cfg),
                exp,
                msg=f"Class-5 generic-word safeguard failed on {raw!r}",
            )
        # Positive counterexamples for Class 5 (generic word accompanied by distinctive token)
        self.assertEqual(
            clean_series_source_value("Balenciaga Classic City", own_brand_names=["Balenciaga"], config=cfg),
            "Classic City",
        )
        self.assertEqual(
            clean_series_source_value("Burberry Monogram Logo", own_brand_names=["Burberry"], config=cfg),
            "Monogram Logo",
        )
        self.assertEqual(
            clean_series_source_value("Dior CD Signature", own_brand_names=["Dior"], config=cfg),
            "CD Signature",
        )

    # 14b. R6.2 strip-before-protect ordering (protected list & lexicon canonical/synonym before R6.3 brand strip)
    def test_r62_strip_before_protected_and_lexicon_match_before_r63_brand_strip(self) -> None:
        cfg = self.official.norm_config

        # Build a purely synthetic lexicon registering official name "Morrow Moon" (+ synonym "Morrow Crescent"),
        # a real series "Starlight" (without brand prefix), a colliding series "Morrow Echo" across two brands,
        # and another brand's series "Vesper Dawn".
        syn_raw: dict[str, Any] = {
            "schema_version": "attr-lexicon-v3",
            "lexicon_version": "3.0.0-synthetic-r62",
            "normalization_version": "R9.1",
            "spec_commit": "synthetic",
            "category_attributes": {
                "箱包": ["brand", "series"],
            },
            "vision_allowed_attributes": {},
            "attribute_rules": {
                "brand": {"value_mode": "concept", "granularity": "exact", "multi_value": False},
                "series": {
                    "value_mode": "concept",
                    "granularity": "exact",
                    "brand_scoped": True,
                    "unique_series_export_global": True,
                    "multi_value": False,
                },
            },
            "concepts": [
                {
                    "concept_id": "brand:morrow",
                    "canonical_label": "Morrow",
                    "attributes": ["brand"],
                    "categories": ["箱包"],
                },
                {
                    "concept_id": "brand:vesper",
                    "canonical_label": "Vesper",
                    "attributes": ["brand"],
                    "categories": ["箱包"],
                },
                {
                    "concept_id": "series:morrow:morrow_moon",
                    "canonical_label": "Morrow Moon",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:morrow",
                },
                {
                    "concept_id": "series:morrow:starlight",
                    "canonical_label": "Starlight",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:morrow",
                },
                {
                    "concept_id": "series:morrow:morrow_echo",
                    "canonical_label": "Morrow Echo",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:morrow",
                },
                {
                    "concept_id": "series:vesper:morrow_echo",
                    "canonical_label": "Morrow Echo",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:vesper",
                },
                {
                    "concept_id": "series:vesper:vesper_dawn",
                    "canonical_label": "Vesper Dawn",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:vesper",
                },
            ],
            "expressions": [
                {
                    "surface": "莫罗",
                    "concept_id": "brand:morrow",
                    "attributes": ["brand"],
                    "categories": ["箱包"],
                    "relation_type": "strict_synonym",
                    "rule_id": "R9.4",
                },
                {
                    "surface": "Morrow Crescent",
                    "concept_id": "series:morrow:morrow_moon",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:morrow",
                    "relation_type": "strict_synonym",
                    "rule_id": "R9.2",
                },
                {
                    "surface": "星光",
                    "concept_id": "series:morrow:starlight",
                    "attributes": ["series"],
                    "categories": ["箱包"],
                    "brand_concept_id": "brand:morrow",
                    "relation_type": "strict_synonym",
                    "rule_id": "R9.2",
                },
            ],
        }
        syn_raw["content_sha256"] = compute_lexicon_content_sha256(syn_raw)
        syn_lex = ConceptLexicon(syn_raw, verify_sha256=True)

        brands = ["Morrow", "莫罗"]
        cats = ["手袋", "单肩包", "Bag"]

        # 1. Exact three counterexamples from M0 re-acceptance (protected list + lexicon concept)
        counterexamples = [
            "Morrow Moon系列",
            "Morrow Moon手袋",
            "手袋/Morrow Moon手袋系列",
        ]
        for raw in counterexamples:
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    protected_series_names=["Morrow Moon"],
                    config=cfg,
                ),
                "Morrow Moon",
                msg=f"Protected list failed on counterexample {raw!r}",
            )
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    lexicon=syn_lex,
                    config=cfg,
                ),
                "Morrow Moon",
                msg=f"Lexicon canonical match failed on counterexample {raw!r}",
            )
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    lexicon=syn_lex,
                    category="箱包",
                    brand_concept_id="brand:morrow",
                    config=cfg,
                ),
                "Morrow Moon",
                msg=f"Scoped lexicon canonical match failed on counterexample {raw!r}",
            )

        # 2. All three combinations: prefix-only, suffix-only, both prefix and suffix (+ -废弃/-重复 tags)
        combo_cases = [
            # Bare official name
            ("Morrow Moon", "Morrow Moon"),
            # Category prefix only
            ("手袋/Morrow Moon", "Morrow Moon"),
            ("手袋/Morrow Moon-废弃", "Morrow Moon"),
            ("单肩包/Morrow Moon-重复", "Morrow Moon"),
            # Trailing suffix only (category, 系列, both orders, spaces, English category)
            ("Morrow Moon系列", "Morrow Moon"),
            ("Morrow Moon手袋", "Morrow Moon"),
            ("Morrow Moon手袋系列", "Morrow Moon"),
            ("Morrow Moon系列手袋", "Morrow Moon"),
            ("Morrow Moon 手袋 系列", "Morrow Moon"),
            ("Morrow Moon Bag系列", "Morrow Moon"),
            ("Morrow Moon系列-废弃", "Morrow Moon"),
            # Both prefix and trailing suffix
            ("手袋/Morrow Moon系列", "Morrow Moon"),
            ("手袋/Morrow Moon手袋", "Morrow Moon"),
            ("手袋/Morrow Moon手袋系列", "Morrow Moon"),
            ("手袋/Morrow Moon系列手袋", "Morrow Moon"),
            ("手袋/Morrow Moon手袋系列-废弃", "Morrow Moon"),
            ("单肩包/Morrow Moon系列手袋-重复-废弃", "Morrow Moon"),
        ]
        for raw, exp in combo_cases:
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    protected_series_names=["Morrow Moon"],
                    config=cfg,
                ),
                exp,
                msg=f"Protected combination failed on {raw!r}",
            )
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    lexicon=syn_lex,
                    config=cfg,
                ),
                exp,
                msg=f"Lexicon combination failed on {raw!r}",
            )

        # 3. Lexicon synonym spelling match & colliding brand-scoped series protection
        synonym_cases = [
            ("Morrow Crescent", "Morrow Crescent"),
            ("手袋/Morrow Crescent", "Morrow Crescent"),
            ("Morrow Crescent系列", "Morrow Crescent"),
            ("Morrow Crescent手袋", "Morrow Crescent"),
            ("手袋/Morrow Crescent手袋系列", "Morrow Crescent"),
            ("手袋/Morrow Echo手袋系列", "Morrow Echo"),
        ]
        for raw, exp in synonym_cases:
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    lexicon=syn_lex,
                    config=cfg,
                ),
                exp,
                msg=f"Lexicon synonym/colliding match failed on {raw!r}",
            )

        # Brand scope isolation: another brand's series does not protect under a mismatched brand_concept_id
        self.assertEqual(
            clean_series_source_value(
                "手袋/Vesper Dawn手袋系列",
                own_brand_names=["Vesper"],
                category_terms=cats,
                lexicon=syn_lex,
                category="箱包",
                brand_concept_id="brand:morrow",
                config=cfg,
            ),
            "Dawn",
        )
        # Same input WITH matching brand_concept_id preserves official name
        self.assertEqual(
            clean_series_source_value(
                "手袋/Vesper Dawn手袋系列",
                own_brand_names=["Vesper"],
                category_terms=cats,
                lexicon=syn_lex,
                category="箱包",
                brand_concept_id="brand:vesper",
                config=cfg,
            ),
            "Vesper Dawn",
        )

        # 4. True brand prefix stripping still strips brand + real series -> real series
        true_brand_prefix_cases = [
            ("Morrow Starlight", "Starlight"),
            ("Morrow Starlight系列", "Starlight"),
            ("Morrow Starlight手袋", "Starlight"),
            ("手袋/Morrow Starlight", "Starlight"),
            ("手袋/Morrow Starlight手袋系列", "Starlight"),
            ("手袋/Morrow Starlight手袋系列-废弃", "Starlight"),
            ("莫罗 星光手袋系列", "星光"),
            ("手袋/莫罗 星光-重复", "星光"),
        ]
        for raw, exp in true_brand_prefix_cases:
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    protected_series_names=["Morrow Moon"],
                    config=cfg,
                ),
                exp,
                msg=f"True brand-prefix strip failed (protected list) on {raw!r}",
            )
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    lexicon=syn_lex,
                    config=cfg,
                ),
                exp,
                msg=f"True brand-prefix strip failed (lexicon) on {raw!r}",
            )

        # Pure category terms and placeholders still resolve to None
        for noise in ("手袋", "手袋系列", "手袋/手袋系列-废弃", "通用系列", "手袋/未知系列-重复"):
            self.assertIsNone(
                clean_series_source_value(
                    noise,
                    own_brand_names=brands,
                    category_terms=cats,
                    protected_series_names=["Morrow Moon"],
                    lexicon=syn_lex,
                    config=cfg,
                ),
                msg=f"Noise/category should return None: {noise!r}",
            )

        # 5. All five R6.3 safeguard classes + mid-word boundary hold with prefix + trailing suffixes
        r63_with_affixes = [
            # Word boundary (mid-word)
            ("手袋/Morrowama手袋系列", "Morrowama"),
            ("手袋/Morrow Handbag系列", "Handbag"),
            # Class 1: empty or only brand remains
            ("手袋/Morrow手袋系列", "Morrow"),
            ("手袋/Morrow Morrow手袋系列", "Morrow Morrow"),
            ("手袋/Morrow 莫罗系列", "Morrow 莫罗"),
            # Class 2: single character remains
            ("手袋/Morrow T手袋系列", "Morrow T"),
            ("手袋/Morrow T.系列-废弃", "Morrow T."),
            # Class 3: pure digits remain
            ("手袋/Morrow 8手袋系列", "Morrow 8"),
            ("手袋/Morrow 1947手袋-重复", "Morrow 1947"),
            # Class 4: collaboration, preposition, or symbol connector
            ("手袋/Morrow x Nova手袋系列", "Morrow x Nova"),
            ("手袋/Morrow de Lune手袋系列", "Morrow de Lune"),
            ("手袋/Morrow-ID手袋系列", "Morrow-ID"),
            ("手袋/Morrow & Co.系列", "Morrow & Co."),
            # Class 5: only generic series word remains
            ("手袋/Morrow Logo手袋系列", "Morrow Logo"),
            ("手袋/Morrow Classic手袋系列", "Morrow Classic"),
            ("手袋/Morrow Signature手袋系列", "Morrow Signature"),
            ("手袋/Morrow Essentials手袋系列", "Morrow Essentials"),
        ]
        for raw, exp in r63_with_affixes:
            self.assertEqual(
                clean_series_source_value(
                    raw,
                    own_brand_names=brands,
                    category_terms=cats,
                    protected_series_names=["Morrow Moon"],
                    lexicon=syn_lex,
                    config=cfg,
                ),
                exp,
                msg=f"R6.3 safeguard regression with affixes failed on {raw!r}",
            )

    # 15. A7 deduplication by (item, attr, atomic_concept) + multi-value & cross-item split controls
    def test_a7_dedup_by_item_attr_atomic_concept_and_cross_item_splits(self) -> None:
        off = self.official

        # Minimal counterexample: 1 item puts 2 synonyms of the SAME function into 2 groups -> 0 syn pairs, 0 split pairs
        gold_single = [
            _gold_rec(
                "d1",
                "cat_watch",
                attrs={"functions": GoldSlot("value", concept_ids=("func_date",), evidence_type="text")},
            )
        ]
        preds_single_dup_split = {
            "d1": _pred_rec(
                "d1",
                "腕表",
                attrs={"functions": ["日期显示", "日历"]},
                groups={"functions": ["g_d1", "g_d2"]},
                lexicon=off,
            )
        }
        a6_1, a7_1 = score_a6_a7(gold_single, preds_single_dup_split, off)
        self.assertEqual(a6_1["wrong_merge_groups"], 0)
        self.assertEqual(a7_1["total_synonym_pairs"], 0)
        self.assertEqual(a7_1["split_pairs"], 0)
        self.assertEqual(a7_1["per_attribute"]["functions"]["total_pairs"], 0)
        self.assertEqual(a7_1["per_attribute"]["functions"]["split_pairs"], 0)
        self.assertEqual(a7_1["diagnostics"]["same_item_concept_multi_group_members"], 1)
        self.assertEqual(
            _naive_a6_a7_oracle([], [("d1", "functions", "func_date", "g_d1", True), ("d1", "functions", "func_date", "g_d2", True)]),
            (0, 0, 0),
        )

        # A6 still catches wrong merge when the second synonym shares a group with a different function
        gold_a6_check = [
            _gold_rec(
                "d1",
                "cat_watch",
                attrs={"functions": GoldSlot("value", concept_ids=("func_date", "func_chronograph"), evidence_type="text")},
            )
        ]
        preds_a6_check = {
            "d1": _pred_rec(
                "d1",
                "腕表",
                attrs={"functions": ["日期显示", "日历", "计时"]},
                groups={"functions": ["g_d1", "g_mix", "g_mix"]},
                lexicon=off,
            )
        }
        a6_mix, a7_mix = score_a6_a7(gold_a6_check, preds_a6_check, off)
        self.assertEqual(a6_mix["wrong_merge_groups"], 1)
        self.assertEqual(a7_mix["total_synonym_pairs"], 0)
        self.assertEqual(a7_mix["split_pairs"], 0)

        # Control 1: 2 items, multi-value, cross-item true split on func_date & unified on func_chronograph
        gold_two = [
            _gold_rec(
                "w1",
                "cat_watch",
                attrs={"functions": GoldSlot("value", concept_ids=("func_date", "func_chronograph"), evidence_type="text")},
            ),
            _gold_rec(
                "w2",
                "cat_watch",
                attrs={"functions": GoldSlot("value", concept_ids=("func_date", "func_chronograph"), evidence_type="text")},
            ),
        ]
        preds_cross_split = {
            "w1": _pred_rec(
                "w1",
                "腕表",
                attrs={"functions": ["日期显示", "计时"]},
                groups={"functions": ["g_date_a", "g_chrono"]},
                lexicon=off,
            ),
            "w2": _pred_rec(
                "w2",
                "腕表",
                attrs={"functions": ["日历", "计时"]},
                groups={"functions": ["g_date_b", "g_chrono"]},
                lexicon=off,
            ),
        }
        a6_cs, a7_cs = score_a6_a7(gold_two, preds_cross_split, off)
        self.assertEqual(a6_cs["wrong_merge_groups"], 0)
        self.assertEqual(a7_cs["total_synonym_pairs"], 2)
        self.assertEqual(a7_cs["split_pairs"], 1)
        self.assertEqual(a7_cs["status"], "fail")

        # Control 2: item 1 has duplicate synonyms in same group g_date_a + item 2 in g_date_a -> 1 syn pair, 0 splits (NOT 3 pairs)
        preds_dup_same_grp = {
            "w1": _pred_rec(
                "w1",
                "腕表",
                attrs={"functions": ["日期显示", "日历", "计时"]},
                groups={"functions": ["g_date_a", "g_date_a", "g_chrono"]},
                lexicon=off,
            ),
            "w2": _pred_rec(
                "w2",
                "腕表",
                attrs={"functions": ["日历", "计时"]},
                groups={"functions": ["g_date_a", "g_chrono"]},
                lexicon=off,
            ),
        }
        _, a7_same = score_a6_a7(gold_two, preds_dup_same_grp, off)
        self.assertEqual(a7_same["total_synonym_pairs"], 2)
        self.assertEqual(a7_same["split_pairs"], 0)
        self.assertEqual(a7_same["status"], "pass")

        # Control 3: item 1 splits func_date into 2 groups + item 2 has func_date in g_date_a -> n=2 (1 pair, 1 split), order-invariant
        for w1_vals, w1_grps in [
            (["日期显示", "日历", "计时"], ["g_date_a", "g_date_b", "g_chrono"]),
            (["日历", "日期显示", "计时"], ["g_date_b", "g_date_a", "g_chrono"]),
        ]:
            preds_asym = {
                "w1": _pred_rec("w1", "腕表", attrs={"functions": w1_vals}, groups={"functions": w1_grps}, lexicon=off),
                "w2": _pred_rec(
                    "w2",
                    "腕表",
                    attrs={"functions": ["日期显示", "计时"]},
                    groups={"functions": ["g_date_a", "g_chrono"]},
                    lexicon=off,
                ),
            }
            _, a7_asym = score_a6_a7(gold_two, preds_asym, off)
            self.assertEqual(a7_asym["total_synonym_pairs"], 2)
            self.assertEqual(a7_asym["split_pairs"], 1)

        # Control 4: both items split func_date identically into (g_date_a, g_date_b) -> still 1 syn pair & 1 split (cannot hide split)
        preds_both_split = {
            "w1": _pred_rec(
                "w1",
                "腕表",
                attrs={"functions": ["日期显示", "日历", "计时"]},
                groups={"functions": ["g_date_a", "g_date_b", "g_chrono"]},
                lexicon=off,
            ),
            "w2": _pred_rec(
                "w2",
                "腕表",
                attrs={"functions": ["日期显示", "日历", "计时"]},
                groups={"functions": ["g_date_a", "g_date_b", "g_chrono"]},
                lexicon=off,
            ),
        }
        _, a7_both = score_a6_a7(gold_two, preds_both_split, off)
        self.assertEqual(a7_both["total_synonym_pairs"], 2)
        self.assertEqual(a7_both["split_pairs"], 1)

        # Control 5: cross-category scalar true split still counted (bag + shoe + apparel color_black)
        gold_xcat = [
            _gold_rec("xc1", "cat_bag", attrs={"color": GoldSlot("value", concept_id="color_black", evidence_type="text")}),
            _gold_rec("xc2", "cat_shoes", attrs={"color": GoldSlot("value", concept_id="color_black", evidence_type="text")}),
            _gold_rec("xc3", "cat_apparel", attrs={"color": GoldSlot("value", concept_id="color_black", evidence_type="text")}),
        ]
        preds_xcat = {
            "xc1": _pred_rec("xc1", "箱包", attrs={"color": "黑色"}, groups={"color": "gc1"}, lexicon=off),
            "xc2": _pred_rec("xc2", "鞋靴", attrs={"color": "黑"}, groups={"color": "gc1"}, lexicon=off),
            "xc3": _pred_rec("xc3", "服装", attrs={"color": "哑光黑"}, groups={"color": "gc2"}, lexicon=off),
        }
        a6_xc, a7_xc = score_a6_a7(gold_xcat, preds_xcat, off)
        self.assertEqual(a6_xc["wrong_merge_groups"], 0)
        self.assertEqual(a7_xc["total_synonym_pairs"], 3)
        self.assertEqual(a7_xc["split_pairs"], 2)

    # 16. Image evidence attribute->part mapping & is_disputed_visual bbox_norm validation
    def test_image_evidence_part_mapping_and_disputed_bbox_validation(self) -> None:
        off = self.official

        # Valid bag record with matching category/color/bag_style/hardware_color parts
        valid_bag = _truth_v3_record(
            _rec_id(0xB0000001),
            "cat_bag",
            dataset_name="lxa_market_products",
            cat_fragment="箱包",
            attributes={
                "color": _concept_slot(
                    "color_black",
                    image_evidences=[_img_ev("bag_col", part="bag_body", bbox=[0.1, 0.1, 0.9, 0.9])],
                ),
                "bag_style": _concept_slot(
                    "bag_style_backpack",
                    image_evidences=[_img_ev("bag_sty", part="bag_body")],
                ),
                "hardware_color": _concept_slot(
                    "hw_gold",
                    image_evidences=[
                        {**_img_ev("bag_hw", part="hardware", bbox=[0.4, 0.3, 0.6, 0.5]), "is_disputed_visual": True}
                    ],
                ),
            },
        )
        valid_bag["category"]["image_evidences"] = [_img_ev("bag_cat", part="overall")]

        # Must pass with both official lexicon and lexicon=None
        validate_gold_record(valid_bag, lexicon=off)
        validate_gold_record(valid_bag, lexicon=None)

        # Acceptance counterexample: swap bag_body and hardware (with or without bbox swap) MUST reject!
        swapped_both = deepcopy(valid_bag)
        swapped_both["attributes"]["color"]["image_evidences"], swapped_both["attributes"]["hardware_color"]["image_evidences"] = (
            swapped_both["attributes"]["hardware_color"]["image_evidences"],
            swapped_both["attributes"]["color"]["image_evidences"],
        )
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(swapped_both, lexicon=off)

        swapped_hw_only = deepcopy(valid_bag)
        swapped_hw_only["attributes"]["hardware_color"]["image_evidences"][0]["part"] = "bag_body"
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(swapped_hw_only, lexicon=off)

        swapped_col_only = deepcopy(valid_bag)
        swapped_col_only["attributes"]["color"]["image_evidences"][0]["part"] = "hardware"
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(swapped_col_only, lexicon=off)

        # Cross-category body mismatch for color (bag color cannot use shoe/garment/jewelry_body/accessory_body/overall)
        for wrong_part in ("shoe", "garment", "jewelry_body", "accessory_body", "overall", "dial"):
            bad = deepcopy(valid_bag)
            bad["attributes"]["color"]["image_evidences"][0]["part"] = wrong_part
            with self.assertRaises(SchemaValidationError, msg=f"Bag color must reject part={wrong_part}"):
                validate_gold_record(bad, lexicon=off)

        # bag_style must reject hardware/overall
        bad_bag_style = deepcopy(valid_bag)
        bad_bag_style["attributes"]["bag_style"]["image_evidences"][0]["part"] = "hardware"
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(bad_bag_style, lexicon=off)

        # category must only accept overall
        bad_cat = deepcopy(valid_bag)
        bad_cat["category"]["image_evidences"][0]["part"] = "bag_body"
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(bad_cat, lexicon=off)

        # All other categories & attributes: positive allowed part + negative mismatched part
        cat_attr_part_cases = [
            ("cat_watch", "xbiao_watch_products", "腕表", "dial_color", "color_black", "dial", "strap"),
            ("cat_watch", "xbiao_watch_products", "腕表", "dial_shape", "shape_round", "dial", "case"),
            ("cat_watch", "xbiao_watch_products", "腕表", "strap_material", "mat_leather", "strap", "dial"),
            ("cat_jewelry", "std_sku_products", "首饰/饰品", "color", "color_gold", "jewelry_body", "bag_body"),
            ("cat_jewelry", "std_sku_products", "首饰/饰品", "jewelry_style", "jewelry_style_ring", "jewelry_body", "hardware"),
            ("cat_jewelry", "std_sku_products", "首饰/饰品", "gemstone", "gem_none", "jewelry_body", "stone_setting"),
            ("cat_apparel", "std_sku_products", "服装", "color", "color_black", "garment", "shoe"),
            ("cat_apparel", "std_sku_products", "服装", "apparel_style", "apparel_style_coat", "garment", "bag_body"),
            ("cat_shoes", "ahs_unmapped_sku_products", "鞋靴", "color", "color_white", "shoe", "garment"),
            ("cat_shoes", "ahs_unmapped_sku_products", "鞋靴", "shoe_style", "shoe_style_boot", "shoe", "bag_body"),
            ("cat_accessory", "ahs_unmapped_sku_products", "配饰", "color", "color_red", "accessory_body", "bag_body"),
            ("cat_accessory", "ahs_unmapped_sku_products", "配饰", "accessory_style", "accessory_style_scarf", "accessory_body", "hardware"),
        ]
        for idx, (cat_cid, ds, frag, attr, cid, ok_part, bad_part) in enumerate(cat_attr_part_cases, start=1):
            ok_rec = _truth_v3_record(
                _rec_id(0xB1000000 + idx),
                cat_cid,
                dataset_name=ds,
                cat_fragment=frag,
                attributes={attr: _concept_slot(cid, image_evidences=[_img_ev(f"ok_{idx}", part=ok_part)])},
            )
            validate_gold_record(ok_rec, lexicon=off)

            bad_rec = deepcopy(ok_rec)
            bad_rec["attributes"][attr]["image_evidences"][0]["part"] = bad_part
            with self.assertRaises(SchemaValidationError, msg=f"{cat_cid}.{attr} must reject part={bad_part}"):
                validate_gold_record(bad_rec, lexicon=off)

        # is_disputed_visual=true MUST have valid normalized bbox_norm with 0 <= left < right <= 1, 0 <= top < bottom <= 1
        # Boundary [0.0, 0.0, 1.0, 1.0] passes
        edge_ok = deepcopy(valid_bag)
        edge_ok["attributes"]["hardware_color"]["image_evidences"][0]["bbox_norm"] = [0.0, 0.0, 1.0, 1.0]
        validate_gold_record(edge_ok, lexicon=off)

        # is_disputed_visual=false without bbox_norm passes
        not_disputed_ok = deepcopy(valid_bag)
        not_disputed_ok["attributes"]["hardware_color"]["image_evidences"][0] = {
            **_img_ev("bag_hw_nd", part="hardware"),
            "is_disputed_visual": False,
        }
        validate_gold_record(not_disputed_ok, lexicon=off)

        # is_disputed_visual=true missing bbox_norm MUST reject
        missing_bbox = deepcopy(valid_bag)
        del missing_bbox["attributes"]["hardware_color"]["image_evidences"][0]["bbox_norm"]
        with self.assertRaises(SchemaValidationError):
            validate_gold_record(missing_bbox, lexicon=off)

        # Invalid bbox_norm cases (out-of-bounds, degenerate, inverted, wrong type/length) MUST reject
        bad_bboxes: list[tuple[str, Any]] = [
            ("none", None),
            ("neg_left", [-0.01, 0.1, 0.5, 0.5]),
            ("over_right", [0.1, 0.1, 1.01, 0.5]),
            ("neg_top", [0.1, -0.2, 0.5, 0.5]),
            ("over_bottom", [0.1, 0.1, 0.5, 1.2]),
            ("equal_x", [0.5, 0.1, 0.5, 0.5]),
            ("inverted_x", [0.7, 0.1, 0.3, 0.5]),
            ("equal_y", [0.1, 0.4, 0.5, 0.4]),
            ("inverted_y", [0.1, 0.8, 0.5, 0.2]),
            ("short_list", [0.1, 0.2, 0.5]),
            ("bool_coord", [True, 0.2, 0.5, 0.8]),
            ("nan_coord", [float("nan"), 0.2, 0.5, 0.8]),
        ]
        for label, bbox_val in bad_bboxes:
            # Rejected on disputed visual evidence
            bad_disp = deepcopy(valid_bag)
            bad_disp["attributes"]["hardware_color"]["image_evidences"][0]["bbox_norm"] = bbox_val
            with self.assertRaises(SchemaValidationError, msg=f"Disputed bbox {label} must reject"):
                validate_gold_record(bad_disp, lexicon=off)
            # Also rejected on non-disputed visual evidence when bbox_norm is supplied
            bad_norm = deepcopy(valid_bag)
            bad_norm["attributes"]["color"]["image_evidences"][0]["bbox_norm"] = bbox_val
            with self.assertRaises(SchemaValidationError, msg=f"Non-disputed bbox {label} must reject"):
                validate_gold_record(bad_norm, lexicon=off)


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
    """64 seeds x 200 scenarios = 12,800 randomized property scenarios on the OFFICIAL v3 lexicon."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = _load_official_lexicon()
        raw_doc = json.loads(OFFICIAL_CONCEPTS_PATH.read_text(encoding="utf-8"))
        cls.raw_by_id: dict[str, dict[str, Any]] = {c["concept_id"]: c for c in raw_doc["concepts"]}

        # Build dynamic pools straight from the official concepts.json
        cls.cat_label_to_id: dict[str, str] = {
            e.canonical_label: cid
            for cid, e in cls.lex.concepts.items()
            if "category" in e.attributes
        }

        # 1. All official hierarchy pairs (attr, cat_lbl, child_id, child_surfs, parent_id, parent_surfs)
        cls.hierarchy_pairs: list[tuple[str, str, str, list[str], str, list[str]]] = []
        for ch_id, pa_id in cls.lex.hierarchy_edges:
            ch = cls.lex.concepts[ch_id]
            pa = cls.lex.concepts[pa_id]
            ch_acs = dict(ch.attr_category_scope)
            pa_acs = dict(pa.attr_category_scope)
            shared_attrs = sorted(set(ch_acs.keys()) & set(pa_acs.keys()))
            ch_surfs = [se["surface"] for se in cls.raw_by_id[ch_id]["synonym_entries"]]
            pa_surfs = [se["surface"] for se in cls.raw_by_id[pa_id]["synonym_entries"]]
            for attr in shared_attrs:
                shared_cats = sorted(set(ch_acs[attr]) & set(pa_acs[attr]))
                if shared_cats:
                    cls.hierarchy_pairs.append((attr, shared_cats[0], ch_id, ch_surfs, pa_id, pa_surfs))

        # 2. Official 16 colors and hardware colors
        cls.color_pool: list[tuple[str, list[str]]] = []
        for cid, e in sorted(cls.lex.concepts.items()):
            if "color" in e.attributes:
                surfs = [se["surface"] for se in cls.raw_by_id[cid]["synonym_entries"]]
                cls.color_pool.append((cid, surfs))

        cls.hw_pool: list[tuple[str, str, list[str]]] = []
        for cid, e in sorted(cls.lex.concepts.items()):
            if "hardware_color" in e.attributes:
                target = e.maps_to_color_concept_id or cid
                surfs = [se["surface"] for se in cls.raw_by_id[cid]["synonym_entries"]]
                cls.hw_pool.append((cid, target, surfs))

        # 3. Official functions concepts (subset with synonyms for A6/A7)
        cls.fn_pool: list[tuple[str, list[str]]] = []
        for cid, e in sorted(cls.lex.concepts.items()):
            if "functions" in e.attributes and e.parent_concept_id is None:
                surfs = [se["surface"] for se in cls.raw_by_id[cid]["synonym_entries"]]
                cls.fn_pool.append((cid, surfs))

        # 4. Official series pools: unique global, requires_brand_scope, and synonym-colliding
        cls.brand_ids: list[str] = sorted(cid for cid, e in cls.lex.concepts.items() if "brand" in e.attributes)
        cls.unique_global_series: list[tuple[str, str, str]] = []
        cls.brand_required_series: list[tuple[str, str, str]] = []
        for cid, e in sorted(cls.lex.concepts.items()):
            if "series" not in e.attributes or not e.brand_scopes:
                continue
            b_cid = e.brand_scopes[0]
            nk = normalize_format(e.canonical_label, attr_code="series", config=cls.lex.norm_config)
            if e.export_global_key and ("series", "腕表", nk) in cls.lex._unique_series_global:
                cls.unique_global_series.append((cid, b_cid, e.canonical_label))
            elif e.requires_brand_scope and ("series", "腕表", nk) in cls.lex._colliding_brand_keys:
                cls.brand_required_series.append((cid, b_cid, e.canonical_label))

    def test_12800_randomized_property_scenarios(self) -> None:
        """Run 64 seeds x 200 scenarios = 12,800 randomized property scenarios against official v3 lexicon."""
        lex = self.lex
        cfg = lex.norm_config
        rules = lex.open_value_rules

        counts = {
            "norm_and_trademark": 0,
            "hypernym_and_reverse_refinement": 0,
            "color_cross_coarse_and_hardware": 0,
            "open_value_and_hard_params": 0,
            "series_scope_and_thresholds": 0,
            "multivalue_and_grouping_a6_a7": 0,
            "consistency_a8_a9": 0,
            "ledger_a10_and_fault_a11": 0,
        }

        total_executed = 0
        for seed in range(PROPERTY_SEEDS):
            rng = random.Random(20261212 + seed * 9973)
            for idx in range(SCENARIOS_PER_SEED):
                total_executed += 1
                kind = idx % 8

                if kind == 0:
                    # Property 1: Official R9.1 format normalization equivalence, ® removal, ×->*, idempotency, model_code TM
                    counts["norm_and_trademark"] += 1
                    left = rng.choice(["Orbit", "Star", "星岸", "月湾", "Alpha9", "100", "Sedna"])
                    right = rng.choice(["Line", "Pro", "系列", "版", "200", "金"])
                    zw = rng.choice(["", "\u200b", "\ufeff"])
                    sp1 = rng.choice(["", " ", "  ", "\u3000"])
                    sp2 = rng.choice(["", " ", "  ", "\u3000"])
                    tm_explicit = f"{left}{sp1}{zw}™{sp2}{right}"
                    tm_fullwidth = f"{left} ＴＭ {right}"
                    tm_attached = f"{left}TM{right}"
                    n1 = normalize_format(tm_explicit, config=cfg)
                    n2 = normalize_format(tm_fullwidth, config=cfg)
                    n3 = normalize_format(tm_attached, config=cfg)
                    self.assertEqual(n1, n2, f"seed={seed} idx={idx}: {tm_explicit!r} vs {tm_fullwidth!r}")
                    self.assertEqual(n1, n3, f"seed={seed} idx={idx}: {tm_explicit!r} vs {tm_attached!r}")
                    self.assertEqual(normalize_format(n1, config=cfg), n1)

                    # ® stripping equivalence per R9.1
                    self.assertEqual(
                        normalize_format(f"{left}®{right}", config=cfg),
                        normalize_format(f"{left}{right}", config=cfg),
                    )
                    # × -> * equivalence per R9.1 punct_map
                    a_n, b_n = rng.randint(10, 50), rng.randint(10, 50)
                    self.assertEqual(
                        normalize_format(f"{a_n} × {b_n}", config=cfg),
                        normalize_format(f"{a_n}*{b_n}", config=cfg),
                    )
                    # Standalone TM segment in model_code preserved
                    seg1 = rng.choice(["AB", "XY", "M9", "K7"])
                    seg2 = str(rng.randint(10, 99))
                    seg3 = str(rng.randint(10, 99))
                    mc_norm = normalize_format(f"{seg1} {seg2} TM {seg3}", attr_code="model_code", config=cfg)
                    self.assertEqual(mc_norm, f"{seg1.lower()} {seg2} tm {seg3}")
                    self.assertNotEqual(mc_norm, f"{seg1.lower()} {seg2}tm{seg3}")
                    # 3ATM and English word spaces preserved
                    ascii_tok = rng.choice(["Waterproof", "Steel", "Line"])
                    self.assertEqual(normalize_format(f"{seg2}ATM {ascii_tok}", config=cfg), f"{seg2}atm {ascii_tok.lower()}")
                    w1, w2 = rng.choice(["New", "Star", "Blue"]), rng.choice(["Wave", "Line", "Moon"])
                    self.assertNotEqual(normalize_format(f"{w1} {w2}", config=cfg), normalize_format(f"{w1}{w2}", config=cfg))

                elif kind == 1:
                    # Property 2: Official 176 hierarchy_edges upward collapse & reverse refinement MUST score WRONG
                    counts["hypernym_and_reverse_refinement"] += 1
                    attr, cat_lbl, child_id, child_surfs, parent_id, parent_surfs = rng.choice(self.hierarchy_pairs)
                    cat_id = self.cat_label_to_id[cat_lbl]
                    direction = rng.choice(["upward_collapse", "reverse_refinement"])
                    if direction == "upward_collapse":
                        g_cid, p_surf = child_id, rng.choice(parent_surfs)
                    else:
                        g_cid, p_surf = parent_id, rng.choice(child_surfs)

                    if attr == "functions":
                        g_slot = GoldSlot("value", concept_ids=(g_cid,), evidence_type="text")
                        p_val: Any = [p_surf]
                    else:
                        g_slot = GoldSlot("value", concept_id=g_cid, evidence_type="text")
                        p_val = p_surf

                    gold = [_gold_rec("r1", cat_id, attrs={attr: g_slot})]
                    preds = {"r1": _pred_rec("r1", cat_lbl, attrs={attr: p_val}, lexicon=lex)}
                    a2, a3, _ = score_a2_a3_a5(gold, preds, lex, min_support=1)
                    cell = a2["cells"][f"{cat_lbl}.{attr}"]
                    self.assertEqual(cell["correct"], 0, f"seed={seed} {direction} {attr} {child_id}/{parent_id}")
                    self.assertEqual(cell["answered"], 1)
                    self.assertEqual(cell["hierarchy_errors"], 1)
                    if direction == "upward_collapse":
                        self.assertEqual(cell["upward_collapse_errors"], 1)
                    else:
                        self.assertEqual(cell["reverse_refinement_errors"], 1)
                    self.assertEqual(a3["cells"][f"{cat_lbl}.{attr}"]["correct"], 0)

                elif kind == 2:
                    # Property 3: Official 16 colors, dial_color (18), hardware_color maps_to_color_concept_id & hw_none
                    counts["color_cross_coarse_and_hardware"] += 1
                    mode = rng.choice(["bag_color", "bag_hw", "watch_dial"])
                    ev_type = rng.choice(["text", "visual"])
                    same_class = rng.choice([True, False])

                    if mode == "bag_hw":
                        hw_a, hw_b = rng.sample(self.hw_pool, 2)
                        # Gold may store either hw_* OR mapped color_* (when colored)
                        gold_cid = rng.choice([hw_a[0], hw_a[1]])
                        pred_surf = rng.choice(hw_a[2] if same_class else hw_b[2])
                        expected_ok = 1 if same_class else 0
                        gold = [_gold_rec("c1", "cat_bag", attrs={"hardware_color": GoldSlot("value", concept_id=gold_cid, evidence_type=ev_type)})]
                        preds = {"c1": _pred_rec("c1", "箱包", attrs={"hardware_color": pred_surf}, lexicon=lex)}
                        a2, _, a5 = score_a2_a3_a5(gold, preds, lex, min_support=1)
                        target_rep = a2 if ev_type == "text" else a5
                        self.assertEqual(target_rep["cells"]["箱包.hardware_color"]["correct"], expected_ok)
                    elif mode == "bag_color":
                        col_a, col_b = rng.sample(self.color_pool, 2)
                        pred_surf = rng.choice(col_a[1] if same_class else col_b[1])
                        expected_ok = 1 if same_class else 0
                        gold = [_gold_rec("c1", "cat_bag", attrs={"color": GoldSlot("value", concept_id=col_a[0], evidence_type=ev_type)})]
                        preds = {"c1": _pred_rec("c1", "箱包", attrs={"color": pred_surf}, lexicon=lex)}
                        a2, _, a5 = score_a2_a3_a5(gold, preds, lex, min_support=1)
                        target_rep = a2 if ev_type == "text" else a5
                        self.assertEqual(target_rep["cells"]["箱包.color"]["correct"], expected_ok)
                    else:
                        col_a, col_b = rng.sample(self.color_pool, 2)
                        pred_surf = rng.choice(col_a[1] if same_class else col_b[1])
                        expected_ok = 1 if same_class else 0
                        gold = [_gold_rec("c1", "cat_watch", attrs={"dial_color": GoldSlot("value", concept_id=col_a[0], evidence_type=ev_type)})]
                        preds = {"c1": _pred_rec("c1", "腕表", attrs={"dial_color": pred_surf}, lexicon=lex)}
                        a2, _, a5 = score_a2_a3_a5(gold, preds, lex, min_support=1)
                        target_rep = a2 if ev_type == "text" else a5
                        self.assertEqual(target_rep["cells"]["腕表.dial_color"]["correct"], expected_ok)

                elif kind == 3:
                    # Property 4: Official open_value_rules.json (all 8 A4 hard params + model_code/movement_model)
                    counts["open_value_and_hard_params"] += 1
                    sub = idx % 4
                    if sub == 0:
                        # Multi-axis dimensions_cm order preservation, trailing .0, missing unit
                        nums = rng.sample(range(5, 60), 3)
                        a_n, b_n, c_n = nums[0], nums[1], nums[2]
                        unit_in, unit_norm = rng.choice([("cm", "cm"), ("厘米", "cm"), ("mm", "mm"), ("毫米", "mm")])
                        sep = rng.choice(["×", "*", "x", " × "])
                        tail = rng.choice(["", ".0", ".00"])
                        gold_key = f"open:dimensions_cm:{a_n}*{b_n}*{c_n}{unit_norm}"
                        gold = [_gold_rec("d1", "cat_bag", attrs={"dimensions_cm": GoldSlot("value", concept_id=gold_key, evidence_type="text")})]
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
                            gold = [_gold_rec("d1", "cat_bag", attrs={"dimensions_cm": GoldSlot("MISSING", evidence_type="none")})]
                            raw_p = f"{a_n}{sep}{b_n}"
                            exp_ok = 0
                        preds = {"d1": _pred_rec("d1", "箱包", attrs={"dimensions_cm": raw_p}, lexicon=lex)}
                        a4 = score_a4(gold, preds, lex)
                        self.assertEqual(a4["answered"], 1)
                        self.assertEqual(a4["correct"], exp_ok)
                    elif sub == 1:
                        # Watch hard params (case_diameter_mm, water_resistance, power_reserve) & A4 exclusion of model_code/movement_model
                        d1, d2 = rng.sample(range(24, 48), 2)
                        wr = rng.choice([30, 50, 100, 300])
                        pr_h = rng.choice([42, 48, 60, 70])
                        gold = [
                            _gold_rec(
                                "w1",
                                "cat_watch",
                                attrs={
                                    "model_code": GoldSlot("value", concept_id="open:model_code:126610ln", evidence_type="text"),
                                    "movement_model": GoldSlot("value", concept_id="open:movement_model:3235", evidence_type="text"),
                                    "case_diameter_mm": GoldSlot("value", concept_id=f"open:case_diameter_mm:{d1}*{d2}mm", evidence_type="text"),
                                    "water_resistance": GoldSlot("value", concept_id=f"open:water_resistance:{wr}m", evidence_type="text"),
                                    "power_reserve": GoldSlot("value", concept_id=f"open:power_reserve:{pr_h}h", evidence_type="text"),
                                },
                            )
                        ]
                        pr_unit = rng.choice(["h", "hr", "hrs", "小时"])
                        wr_unit = rng.choice(["m", "米"])
                        preds = {
                            "w1": _pred_rec(
                                "w1",
                                "腕表",
                                attrs={
                                    "model_code": "BAD-CODE",
                                    "movement_model": "BAD-MOV",
                                    "case_diameter_mm": f"{d1}.0x{d2}.0毫米",
                                    "water_resistance": f"{wr}{wr_unit}",
                                    "power_reserve": f"{pr_h}{pr_unit}",
                                },
                                lexicon=lex,
                            )
                        }
                        a4 = score_a4(gold, preds, lex)
                        self.assertEqual(a4["answered"], 3)
                        self.assertEqual(a4["correct"], 3)
                    elif sub == 2:
                        # ring_or_size: ring number vs length vs 均码/F
                        sz = rng.randint(8, 22)
                        rc = rng.choice(["ring_eq", "len_eq", "ring_vs_len", "free_eq"])
                        if rc == "ring_eq":
                            self.assertEqual(
                                parse_open_value("ring_or_size", f"{sz}号", norm_config=cfg, open_rules=rules).canonical_key,
                                parse_open_value("ring_or_size", f"{sz}码", norm_config=cfg, open_rules=rules).canonical_key,
                            )
                        elif rc == "len_eq":
                            self.assertEqual(
                                parse_open_value("ring_or_size", f"{sz}.0 cm", norm_config=cfg, open_rules=rules).canonical_key,
                                parse_open_value("ring_or_size", f"{sz}厘米", norm_config=cfg, open_rules=rules).canonical_key,
                            )
                        elif rc == "ring_vs_len":
                            self.assertNotEqual(
                                parse_open_value("ring_or_size", f"{sz}", norm_config=cfg, open_rules=rules).canonical_key,
                                parse_open_value("ring_or_size", f"{sz}cm", norm_config=cfg, open_rules=rules).canonical_key,
                            )
                        else:
                            self.assertEqual(
                                parse_open_value("ring_or_size", "均码", norm_config=cfg, open_rules=rules).canonical_key,
                                parse_open_value("ring_or_size", "F", norm_config=cfg, open_rules=rules).canonical_key,
                            )
                    else:
                        # season_year & season
                        yr = rng.randint(2015, 2026)
                        self.assertEqual(
                            parse_open_value("season_year", f"{yr}年", norm_config=cfg, open_rules=rules).canonical_key,
                            parse_open_value("season_year", f"{yr}", norm_config=cfg, open_rules=rules).canonical_key,
                        )
                        s_char = rng.choice(["春", "夏", "秋", "冬"])
                        self.assertEqual(
                            parse_open_value("season", s_char, norm_config=cfg, open_rules=rules).canonical_key,
                            parse_open_value("season", f"{s_char}季", norm_config=cfg, open_rules=rules).canonical_key,
                        )

                elif kind == 4:
                    # Property 5: Official series brand scoping + exact thresholds vs Fraction oracle (A1/A2/A3/A5)
                    counts["series_scope_and_thresholds"] += 1
                    sub_case = idx % 4
                    if sub_case == 0:
                        # Official series brand scoping (unique global vs brand-required vs conflicting brand)
                        if rng.random() < 0.5:
                            s_cid, owner_b, canon = rng.choice(self.unique_global_series)
                            other_b = rng.choice([b for b in self.brand_ids if b != owner_b])
                            self.assertEqual(lex.lookup("series", canon, category="腕表", brand_concept_id=None).concept_id, s_cid)
                            self.assertEqual(lex.lookup("series", canon, category="腕表", brand_concept_id=owner_b).concept_id, s_cid)
                            bad = lex.lookup("series", canon, category="腕表", brand_concept_id=other_b)
                            self.assertFalse(bad.matched)
                            self.assertEqual(bad.reason, "scope_mismatch")
                        else:
                            s_cid, owner_b, canon = rng.choice(self.brand_required_series)
                            no_b = lex.lookup("series", canon, category="腕表", brand_concept_id=None)
                            self.assertFalse(no_b.matched)
                            self.assertEqual(no_b.reason, "ambiguous_brand_required")
                            yes_b = lex.lookup("series", canon, category="腕表", brand_concept_id=owner_b)
                            self.assertTrue(yes_b.matched)
                            self.assertEqual(yes_b.concept_id, s_cid)
                    elif sub_case == 1:
                        # A1 exact Fraction oracle
                        n_pos = rng.randint(20, 60)
                        n_hn = rng.randint(10, 50)
                        gold = [_gold_rec(f"p{i}", "cat_watch", role="positive") for i in range(n_pos)] + [
                            _gold_rec(f"h{i}", "cat_non_target", role="hard_negative") for i in range(n_hn)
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
                        res = score_a1(gold, preds, lex)
                        exp_pass = (Fraction(exp_ok, n_pos + n_hn) >= Fraction(98, 100)) and (
                            Fraction(exp_hn_ft, n_hn) <= Fraction(2, 100)
                        )
                        self.assertEqual(res["overall"]["correct"], exp_ok)
                        self.assertEqual(res["hard_negative_false_target"]["false_target_count"], exp_hn_ft)
                        self.assertEqual(res["status"] == "pass", exp_pass)
                    elif sub_case == 2:
                        # Small sample boundary 9/10/11 + abstention + missing rows
                        sup = rng.choice([9, 10, 11])
                        n_miss_row = rng.randint(0, 2)
                        n_abstain = rng.randint(0, sup - n_miss_row)
                        n_ans = sup - n_miss_row - n_abstain
                        n_ok = rng.randint(0, n_ans) if n_ans > 0 else 0
                        gold = [
                            _gold_rec(f"s{i}", "cat_bag", attrs={"material": GoldSlot("value", concept_id="mat_calfskin", evidence_type="text")})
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
                        a2, a3, _ = score_a2_a3_a5(gold, preds, lex, min_support=10)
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
                        # A5 visual pool: judgeable + unverifiable + MISSING hallucination + abstention
                        sup = rng.choice([9, 10, 12])
                        n_unv = rng.randint(1, 3)
                        n_miss_hall = rng.randint(0, 2)
                        all_abstain = rng.choice([True, False])
                        gold = (
                            [_gold_rec(f"v{i}", "cat_bag", attrs={"color": GoldSlot("value", concept_id="color_black", evidence_type="visual")}) for i in range(sup)]
                            + [_gold_rec(f"u{i}", "cat_bag", attrs={"color": GoldSlot("unverifiable", evidence_type="visual")}) for i in range(n_unv)]
                            + [_gold_rec(f"m{i}", "cat_bag", attrs={"color": GoldSlot("MISSING", evidence_type="none")}) for i in range(n_miss_hall)]
                        )
                        preds = {}
                        exp_ok = exp_ans = exp_cov = 0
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
                            preds[f"u{i}"] = _pred_rec(f"u{i}", "箱包", attrs={"color": "红色"})
                        for i in range(n_miss_hall):
                            if not all_abstain:
                                preds[f"m{i}"] = _pred_rec(f"m{i}", "箱包", attrs={"color": "黑色"})
                                exp_ans += 1
                            else:
                                preds[f"m{i}"] = _pred_rec(f"m{i}", "箱包", attrs={"color": "MISSING"})
                        _, _, a5 = score_a2_a3_a5(gold, preds, lex, min_support=10)
                        c5 = a5["cells"]["箱包.color"]
                        self.assertEqual(c5["excluded_unverifiable"], n_unv)
                        self.assertEqual(c5["coverage_num"], exp_cov)
                        self.assertEqual(c5["answered"], exp_ans)
                        self.assertEqual(c5["correct"], exp_ok)
                        if sup < 10:
                            self.assertEqual(c5["status"], "report_only")
                        elif exp_ans == 0:
                            self.assertEqual(c5["status"], "no_prediction")
                        else:
                            self.assertEqual(c5["status"] == "pass", Fraction(exp_ok, exp_ans) >= Fraction(90, 100))

                elif kind == 5:
                    # Property 6: Official concepts A6 & A7 cross-checked against independent brute-force oracle
                    counts["multivalue_and_grouping_a6_a7"] += 1
                    n_items = rng.randint(4, 10)
                    gold = []
                    preds = {}
                    oracle_scalar: list[tuple[str, str, str, str]] = []
                    oracle_mv: list[tuple[str, str, str, str, bool]] = []
                    gid_pool = [f"g{k}" for k in range(rng.randint(2, 5))]
                    fn_subset = rng.sample(self.fn_pool, 6)
                    mat_choices = [
                        ("mat_calfskin", "小牛皮"),
                        ("mat_cowhide", "牛皮"),
                        ("mat_leather", "皮革"),
                    ]
                    for i in range(n_items):
                        rid = f"it{i}"
                        if i % 2 == 0:
                            chosen_fns = rng.sample(fn_subset, rng.randint(1, 3))
                            gold_fn_ids = tuple(c for c, _ in chosen_fns)
                            gold.append(
                                _gold_rec(
                                    rid,
                                    "cat_watch",
                                    attrs={
                                        "case_material": GoldSlot("value", concept_id="mat_316l_steel", evidence_type="text"),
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
                            if rng.random() < 0.3:
                                extra_cands = [x for x in fn_subset if x[0] not in gold_fn_ids]
                                if extra_cands:
                                    ec, esurfs = rng.choice(extra_cands)
                                    eg = rng.choice(gid_pool)
                                    pred_fns.append(rng.choice(esurfs))
                                    pred_fn_gids.append(eg)
                                    oracle_mv.append((rid, "functions", ec, eg, False))
                            if rng.random() < 0.2:
                                pred_fns.append("合成未知功能")
                                pred_fn_gids.append(rng.choice(gid_pool))
                            combined = list(zip(pred_fns, pred_fn_gids))
                            rng.shuffle(combined)
                            g_cm = rng.choice(gid_pool)
                            oracle_scalar.append((rid, "case_material", "mat_316l_steel", g_cm))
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
                                lexicon=lex,
                            )
                        else:
                            cat_id, cat_lbl = rng.choice([("cat_bag", "箱包"), ("cat_accessory", "配饰")])
                            mc, msurf = rng.choice(mat_choices)
                            g_m = rng.choice(gid_pool)
                            gold.append(_gold_rec(rid, cat_id, attrs={"material": GoldSlot("value", concept_id=mc, evidence_type="text")}))
                            oracle_scalar.append((rid, "material", mc, g_m))
                            preds[rid] = _pred_rec(
                                rid,
                                cat_lbl,
                                attrs={"material": msurf},
                                groups={"material": g_m},
                                lexicon=lex,
                            )
                    a6, a7 = score_a6_a7(gold, preds, lex)
                    exp_wm, exp_split, exp_total = _naive_a6_a7_oracle(oracle_scalar, oracle_mv)
                    self.assertEqual(a6["wrong_merge_groups"], exp_wm, f"seed={seed} idx={idx} A6 oracle mismatch")
                    self.assertEqual(a7["split_pairs"], exp_split, f"seed={seed} idx={idx} A7 split mismatch")
                    self.assertEqual(a7["total_synonym_pairs"], exp_total, f"seed={seed} idx={idx} A7 total mismatch")
                    if exp_total > 0:
                        self.assertEqual(a7["status"] == "pass", Fraction(exp_split, exp_total) <= Fraction(5, 100))

                elif kind == 6:
                    # Property 7: A8/A9 partition invariance using official concepts
                    counts["consistency_a8_a9"] += 1
                    exp_ids = [f"k{i}" for i in range(6)]
                    run_a: dict[str, PredictionRecord] = {}
                    run_b: dict[str, PredictionRecord] = {}
                    perm_map = {f"ga{j}": f"gb_{rng.randint(100, 999)}_{j}" for j in range(4)}
                    for i, rid in enumerate(exp_ids):
                        g_c = f"ga{i % 2}"
                        run_a[rid] = _pred_rec(
                            rid,
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": g_c, "functions": ["ga2", "ga3"]},
                            lexicon=lex,
                        )
                        run_b[rid] = _pred_rec(
                            rid,
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["计时", "日期显示"]},
                            groups={"dial_color": perm_map[g_c], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=lex,
                        )
                    mutation = rng.choice(["rename_only", "move_member", "swap_fn_group", "drop_one", "drop_both"])
                    if mutation == "rename_only":
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, lex)
                        self.assertEqual(res["status"], "pass")
                        self.assertEqual(res["consistent_attributes"], 2)
                    elif mutation == "move_member":
                        run_b["k0"] = _pred_rec(
                            "k0",
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": perm_map["ga1"], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=lex,
                        )
                        res = score_a8_or_a9("A9", run_a, run_b, exp_ids, lex)
                        self.assertIn("dial_color", res["divergent_attributes"])
                        self.assertEqual(res["status"], "fail")
                    elif mutation == "swap_fn_group":
                        run_b["k0"] = _pred_rec(
                            "k0",
                            "腕表",
                            attrs={"dial_color": "黑色", "functions": ["日期显示", "计时"]},
                            groups={"dial_color": perm_map["ga0"], "functions": [perm_map["ga3"], perm_map["ga2"]]},
                            lexicon=lex,
                        )
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, lex)
                        self.assertIn("functions", res["divergent_attributes"])
                        self.assertEqual(res["status"], "fail")
                    elif mutation == "drop_one":
                        del run_b["k5"]
                        res = score_a8_or_a9("A8", run_a, run_b, exp_ids, lex)
                        self.assertEqual(res["status"], "fail")
                        self.assertEqual(res["missing_expected_ids_b"], ["k5"])
                    else:
                        del run_a["k5"]
                        del run_b["k5"]
                        res = score_a8_or_a9("A9", run_a, run_b, exp_ids, lex)
                        self.assertEqual(res["status"], "fail")
                        self.assertEqual(res["missing_expected_ids_a"], ["k5"])
                        self.assertEqual(res["missing_expected_ids_b"], ["k5"])

                else:
                    # Property 8: A10 ledger & A11 fault injection randomized checks
                    counts["ledger_a10_and_fault_a11"] += 1
                    if idx % 16 == 7:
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
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "其他"})
                        elif outcome == "ok_swallow":
                            if scope == "record":
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", item_status="ok")
                            else:
                                preds_f["rf1"] = _pred_rec("rf1", "腕表", attrs={"brand": "MISSING"})
                        r11 = score_a11([inj], preds_f)
                        self.assertEqual(r11["status"] == "pass", outcome == "proper_failed")

        self.assertEqual(total_executed, PROPERTY_SEEDS * SCENARIOS_PER_SEED)
        self.assertEqual(total_executed, 12800)
        for k, v in counts.items():
            self.assertEqual(v, 1600, f"Property bucket {k} count={v} != 1600")


class TestOfficialV3EndToEndSmoke(unittest.TestCase):
    """End-to-end CLI smoke test using purely synthetic truth_schema_v3 data generated from public v3 vocab."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lex = _load_official_lexicon()
        raw_doc = json.loads(OFFICIAL_CONCEPTS_PATH.read_text(encoding="utf-8"))
        cls.raw_by_id: dict[str, dict[str, Any]] = {c["concept_id"]: c for c in raw_doc["concepts"]}

    def _pick_surface(self, rng: random.Random, cid: str) -> str:
        entries = self.raw_by_id[cid]["synonym_entries"]
        return rng.choice(entries)["surface"]

    def _concepts_for(self, attr: str, cat_label: str) -> list[str]:
        out: list[str] = []
        for cid, e in sorted(self.lex.concepts.items()):
            acs = dict(e.attr_category_scope)
            if attr in acs and cat_label in acs[attr]:
                out.append(cid)
        return out

    def _synthesize_smoke_bundle(self, seed: int = 20261212) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        """Generate 180 synthetic truth_schema_v3 records + matching predictions + A10 + A11 purely from public v3 vocab."""
        rng = random.Random(seed)
        lex = self.lex

        # Precompute public pools per category
        brands = self._concepts_for("brand", "腕表")[:25]
        series_by_brand: dict[str, list[str]] = {}
        global_series: list[str] = []
        for cid, e in sorted(lex.concepts.items()):
            if "series" in e.attributes and e.brand_scopes:
                b = e.brand_scopes[0]
                if b in brands:
                    series_by_brand.setdefault(b, []).append(cid)
                nk = normalize_format(e.canonical_label, attr_code="series", config=lex.norm_config)
                if e.export_global_key and ("series", "腕表", nk) in lex._unique_series_global and len(global_series) < 40:
                    global_series.append(cid)

        watch_pools = {
            "sex": self._concepts_for("sex", "腕表"),
            "movement_type": self._concepts_for("movement_type", "腕表"),
            "case_material": self._concepts_for("case_material", "腕表"),
            "bezel_material": self._concepts_for("bezel_material", "腕表"),
            "crystal_material": self._concepts_for("crystal_material", "腕表"),
            "dial_color": self._concepts_for("dial_color", "腕表"),
            "dial_shape": self._concepts_for("dial_shape", "腕表"),
            "strap_material": self._concepts_for("strap_material", "腕表"),
            "buckle_type": self._concepts_for("buckle_type", "腕表"),
            "functions": self._concepts_for("functions", "腕表")[:20],
        }
        bag_pools = {
            "color": self._concepts_for("color", "箱包"),
            "material": self._concepts_for("material", "箱包"),
            "bag_style": self._concepts_for("bag_style", "箱包"),
            "size_class": self._concepts_for("size_class", "箱包"),
            "hardware_color": self._concepts_for("hardware_color", "箱包"),
        }
        jew_pools = {
            "color": self._concepts_for("color", "首饰/饰品"),
            "material": self._concepts_for("material", "首饰/饰品"),
            "jewelry_style": self._concepts_for("jewelry_style", "首饰/饰品"),
            "metal": self._concepts_for("metal", "首饰/饰品"),
            "gemstone": self._concepts_for("gemstone", "首饰/饰品"),
        }
        app_pools = {
            "color": self._concepts_for("color", "服装"),
            "material": self._concepts_for("material", "服装"),
            "apparel_style": self._concepts_for("apparel_style", "服装"),
            "sex": self._concepts_for("sex", "服装"),
        }
        shoe_pools = {
            "color": self._concepts_for("color", "鞋靴"),
            "material": self._concepts_for("material", "鞋靴"),
            "shoe_style": self._concepts_for("shoe_style", "鞋靴"),
            "sex": self._concepts_for("sex", "鞋靴"),
        }
        acc_pools = {
            "color": self._concepts_for("color", "配饰"),
            "material": self._concepts_for("material", "配饰"),
            "accessory_style": self._concepts_for("accessory_style", "配饰"),
        }

        gold_rows: list[dict[str, Any]] = []
        pred_rows: list[dict[str, Any]] = []
        ledger_group_members: dict[tuple[str, str], set[str]] = {}
        seq = 1

        def add_group_member(attr: str, gid: str, rid: str) -> None:
            ledger_group_members.setdefault((attr, gid), set()).add(rid)

        # 6 categories x 25 positive records = 150 positive records
        cat_specs = [
            ("cat_watch", "腕表", "xbiao_watch_products"),
            ("cat_bag", "箱包", "lxa_market_products"),
            ("cat_jewelry", "首饰/饰品", "std_sku_products"),
            ("cat_apparel", "服装", "std_sku_products"),
            ("cat_shoes", "鞋靴", "ahs_unmapped_sku_products"),
            ("cat_accessory", "配饰", "ahs_unmapped_sku_products"),
        ]

        for cat_cid, cat_lbl, ds in cat_specs:
            for i in range(25):
                rid = _rec_id(seq)
                seq += 1
                g_attrs: dict[str, Any] = {}
                p_attrs: dict[str, Any] = {}
                p_groups: dict[str, Any] = {}

                # Brand + Series (mix of brand-scoped & missing-brand global unique series)
                if i < 20:
                    b_cid = rng.choice(brands)
                    b_surf = self._pick_surface(rng, b_cid)
                    g_attrs["brand"] = _concept_slot(b_cid, text_evidences=[_text_ev(b_surf, source_type="structured", ptr="/brand_name")])
                    p_attrs["brand"] = self._pick_surface(rng, b_cid)
                    p_groups["brand"] = f"grp_brand_{b_cid}"
                    add_group_member("brand", p_groups["brand"], rid)

                    b_series = series_by_brand.get(b_cid)
                    if b_series:
                        s_cid = rng.choice(b_series)
                        s_surf = self._pick_surface(rng, s_cid)
                        g_attrs["series"] = _concept_slot(s_cid, text_evidences=[_text_ev(s_surf)])
                        p_attrs["series"] = self._pick_surface(rng, s_cid)
                        p_groups["series"] = f"grp_series_{s_cid}"
                        add_group_member("series", p_groups["series"], rid)
                    else:
                        g_attrs["series"] = _concept_slot(None, status="MISSING")
                        p_attrs["series"] = "MISSING"
                else:
                    # Missing brand + unique global series -> resolves via export_global_key!
                    g_attrs["brand"] = _concept_slot(None, status="MISSING")
                    p_attrs["brand"] = "MISSING"
                    s_cid = rng.choice(global_series)
                    s_surf = lex.concepts[s_cid].canonical_label
                    g_attrs["series"] = _concept_slot(s_cid, text_evidences=[_text_ev(s_surf)])
                    p_attrs["series"] = s_surf
                    p_groups["series"] = f"grp_series_{s_cid}"
                    add_group_member("series", p_groups["series"], rid)

                # model_code (open_value_slot, A2/A3)
                mc_canon = f"MC-{1000 + seq}-AB"
                g_attrs["model_code"] = _open_slot(mc_canon, raw_value=f"{mc_canon} F", open_rule_id="model_code", text_evidences=[_text_ev(mc_canon)])
                p_attrs["model_code"] = f"{mc_canon} F" if (i % 2 == 0) else mc_canon.lower()
                p_groups["model_code"] = f"grp_mc_{mc_canon.lower()}"
                add_group_member("model_code", p_groups["model_code"], rid)

                if cat_cid == "cat_watch":
                    for attr in ("sex", "movement_type", "case_material", "bezel_material", "crystal_material", "buckle_type"):
                        cid = rng.choice(watch_pools[attr])
                        g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    # Visual pool for dial_color / dial_shape / strap_material (15 judgeable + 2 unverifiable + 8 text)
                    for attr, part in (("dial_color", "dial"), ("dial_shape", "dial"), ("strap_material", "strap")):
                        cid = rng.choice(watch_pools[attr])
                        if i < 15:
                            g_attrs[attr] = _concept_slot(cid, image_evidences=[_img_ev(f"{rid}_{attr}", part=part)])
                            p_attrs[attr] = self._pick_surface(rng, cid)
                            p_groups[attr] = f"grp_{attr}_{cid}"
                            add_group_member(attr, p_groups[attr], rid)
                        elif i < 17:
                            g_attrs[attr] = _concept_slot(None, status="无法判定", image_evidences=[_img_ev(f"{rid}_{attr}", part=part)])
                            p_attrs[attr] = "MISSING"
                        else:
                            g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                            p_attrs[attr] = self._pick_surface(rng, cid)
                            p_groups[attr] = f"grp_{attr}_{cid}"
                            add_group_member(attr, p_groups[attr], rid)

                    # Watch open values
                    mv_num = f"CAL-{3000 + i}"
                    g_attrs["movement_model"] = _open_slot(mv_num, raw_value=f"Cal.{mv_num}", open_rule_id="movement_model", text_evidences=[_text_ev(f"Cal.{mv_num}")])
                    p_attrs["movement_model"] = f"Calibre {mv_num}" if i % 2 == 0 else f"Cal.{mv_num}"

                    d_mm = 36 + (i % 10)
                    g_attrs["case_diameter_mm"] = _open_slot(f"{d_mm}mm", raw_value=f"{d_mm}毫米", open_rule_id="case_diameter_mm", text_evidences=[_text_ev(f"{d_mm}毫米")])
                    p_attrs["case_diameter_mm"] = f"{d_mm}.0 毫米" if i % 2 == 0 else f"{d_mm}mm"

                    th_mm = f"{9 + (i % 5)}.5"
                    g_attrs["case_thickness_mm"] = _open_slot(f"{th_mm}mm", raw_value=f"{th_mm}mm", open_rule_id="case_thickness_mm", text_evidences=[_text_ev(f"{th_mm}mm")])
                    p_attrs["case_thickness_mm"] = f"{th_mm}0毫米"

                    wr_val = rng.choice(["30m", "50m", "100m", "3atm"])
                    g_attrs["water_resistance"] = _open_slot(wr_val, raw_value=wr_val, open_rule_id="water_resistance", text_evidences=[_text_ev(wr_val)])
                    p_attrs["water_resistance"] = wr_val.replace("m", "米") if wr_val.endswith("m") and not wr_val.endswith("atm") else wr_val.upper()

                    pr_val = "70h" if i % 3 != 0 else "3日"
                    g_attrs["power_reserve"] = _open_slot(pr_val, raw_value=pr_val, open_rule_id="power_reserve", text_evidences=[_text_ev(pr_val)])
                    p_attrs["power_reserve"] = "70小时" if pr_val == "70h" else "3日"

                    # Multi-value functions
                    fns = rng.sample(watch_pools["functions"], rng.randint(1, 3))
                    g_attrs["functions"] = _multi_concept_slot(fns, text_evidences=[_text_ev("功能")])
                    p_attrs["functions"] = [self._pick_surface(rng, f) for f in fns]
                    p_groups["functions"] = [f"grp_func_{f}" for f in fns]
                    for fg in p_groups["functions"]:
                        add_group_member("functions", fg, rid)

                elif cat_cid == "cat_bag":
                    for attr in ("material", "size_class"):
                        cid = rng.choice(bag_pools[attr])
                        g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    for attr, part in (("color", "bag_body"), ("bag_style", "bag_body"), ("hardware_color", "hardware")):
                        cid = rng.choice(bag_pools[attr])
                        # For hardware_color, alternate storing hw_* vs mapped color_* in truth!
                        gold_cid = lex.resolve_concept_id(attr, cid) if (attr == "hardware_color" and i % 2 == 1) else cid
                        target_grp_cid = lex.resolve_concept_id(attr, cid)
                        if i < 15:
                            g_attrs[attr] = _concept_slot(gold_cid, image_evidences=[_img_ev(f"{rid}_{attr}", part=part)])
                        else:
                            g_attrs[attr] = _concept_slot(gold_cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{target_grp_cid}"
                        add_group_member(attr, p_groups[attr], rid)

                    dim_a, dim_b, dim_c = 20 + (i % 10), 12 + (i % 6), 7 + (i % 5)
                    g_attrs["dimensions_cm"] = _open_slot(f"{dim_a}*{dim_b}*{dim_c}cm", text_evidences=[_text_ev(f"{dim_a}×{dim_b}×{dim_c}厘米")])
                    p_attrs["dimensions_cm"] = f"{dim_a}.0x{dim_b}.0x{dim_c}.0 厘米"
                    sy = rng.choice(["2024", "FW25", "25C"])
                    g_attrs["season_year"] = _open_slot(sy, text_evidences=[_text_ev(sy)])
                    p_attrs["season_year"] = f"{sy}年" if sy.isdigit() else sy

                elif cat_cid == "cat_jewelry":
                    for attr in ("material", "metal"):
                        cid = rng.choice(jew_pools[attr])
                        g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    for attr, part in (("color", "jewelry_body"), ("jewelry_style", "jewelry_body"), ("gemstone", "jewelry_body")):
                        cid = rng.choice(jew_pools[attr])
                        if i < 15:
                            g_attrs[attr] = _concept_slot(cid, image_evidences=[_img_ev(f"{rid}_{attr}", part=part)])
                        else:
                            g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    rs = rng.choice(["12号", "45cm", "均码"])
                    g_attrs["ring_or_size"] = _open_slot(rs, text_evidences=[_text_ev(rs)])
                    p_attrs["ring_or_size"] = {"12号": "12", "45cm": "45 厘米", "均码": "F"}[rs]

                elif cat_cid == "cat_apparel":
                    for attr in ("material", "sex"):
                        cid = rng.choice(app_pools[attr])
                        g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    for attr in ("color", "apparel_style"):
                        cid = rng.choice(app_pools[attr])
                        if i < 15:
                            g_attrs[attr] = _concept_slot(cid, image_evidences=[_img_ev(f"{rid}_{attr}", part="garment")])
                        else:
                            g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    sn = rng.choice(["FW25", "冬季", "早春", "2025春夏"])
                    g_attrs["season"] = _open_slot(sn, text_evidences=[_text_ev(sn)])
                    p_attrs["season"] = "冬" if sn == "冬季" else sn

                elif cat_cid == "cat_shoes":
                    for attr in ("material", "sex"):
                        cid = rng.choice(shoe_pools[attr])
                        g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)
                    for attr in ("color", "shoe_style"):
                        cid = rng.choice(shoe_pools[attr])
                        if i < 15:
                            g_attrs[attr] = _concept_slot(cid, image_evidences=[_img_ev(f"{rid}_{attr}", part="shoe")])
                        else:
                            g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)

                else:  # cat_accessory
                    cid_m = rng.choice(acc_pools["material"])
                    g_attrs["material"] = _concept_slot(cid_m, text_evidences=[_text_ev(self._pick_surface(rng, cid_m))])
                    p_attrs["material"] = self._pick_surface(rng, cid_m)
                    p_groups["material"] = f"grp_material_{cid_m}"
                    add_group_member("material", p_groups["material"], rid)
                    for attr in ("color", "accessory_style"):
                        cid = rng.choice(acc_pools[attr])
                        if i < 15:
                            g_attrs[attr] = _concept_slot(cid, image_evidences=[_img_ev(f"{rid}_{attr}", part="accessory_body")])
                        else:
                            g_attrs[attr] = _concept_slot(cid, text_evidences=[_text_ev(self._pick_surface(rng, cid))])
                        p_attrs[attr] = self._pick_surface(rng, cid)
                        p_groups[attr] = f"grp_{attr}_{cid}"
                        add_group_member(attr, p_groups[attr], rid)

                gold_rows.append(
                    _truth_v3_record(
                        rid,
                        cat_cid,
                        dataset_name=ds,
                        is_hard_negative=False,
                        attributes=g_attrs,
                        cat_fragment=cat_lbl,
                    )
                )
                pred_rows.append(
                    {
                        "record_id": rid,
                        "item_status": "ok",
                        "category": self._pick_surface(rng, cat_cid),
                        "attributes": p_attrs,
                        "groups": p_groups,
                    }
                )

        # 30 hard negatives (24 non-target + 6 reclassified target hard negatives)
        for j in range(30):
            rid = _rec_id(seq)
            seq += 1
            if j < 24:
                cat_cid = "cat_non_target"
                frag = "空表盒"
                stratum = "non_target_box"
            else:
                cat_cid = "cat_accessory"
                frag = "丝巾"
                stratum = "reclassified_accessory"
            gold_rows.append(
                _truth_v3_record(
                    rid,
                    cat_cid,
                    dataset_name="lxa_market_products",
                    is_hard_negative=True,
                    hard_negative_stratum=stratum,
                    attributes={},
                    cat_fragment=frag,
                )
            )
            pred_rows.append(
                {
                    "record_id": rid,
                    "item_status": "ok",
                    "category": lex.concepts[cat_cid].canonical_label,
                    "attributes": {},
                    "groups": {},
                }
            )

        # Build matching A10 ledger snapshot (including 1 valid 0/0 empty group)
        ledger = {
            "schema_version": "attr-ledger-v3",
            "recorded_source": "pi_attr_groups.hit_count",
            "actual_source": "pi_item_observations_join_aliases",
            "groups": [
                {
                    "group_id": gid,
                    "attr_code": attr,
                    "status": "active",
                    "recorded_hit_count": len(rids),
                    "item_keys": sorted(rids),
                    "distinct_item_count": len(rids),
                }
                for (attr, gid), rids in sorted(ledger_group_members.items())
            ]
            + [
                {
                    "group_id": "grp_empty_zero_zero",
                    "attr_code": "color",
                    "status": "active",
                    "recorded_hit_count": 0,
                    "item_keys": [],
                    "distinct_item_count": 0,
                }
            ],
        }

        # Build A11 fault manifest & fault predictions
        fault_manifest = {
            "injections": [
                {"record_id": "rec_ff000001", "fault_type": "timeout", "scope": "record"},
                {"record_id": "rec_ff000002", "fault_type": "upstream_error", "scope": "record"},
                {"record_id": "rec_ff000003", "fault_type": "json_parse_error", "scope": "attribute", "attr_code": "brand"},
            ]
        }
        fault_preds = [
            {"record_id": "rec_ff000001", "item_status": "FAILED", "category": "FAILED", "attributes": {}, "groups": {}},
            {"record_id": "rec_ff000002", "item_status": "FAILED", "category": "FAILED", "attributes": {}, "groups": {}},
            {"record_id": "rec_ff000003", "item_status": "ok", "category": "腕表", "attributes": {"brand": "FAILED"}, "groups": {}},
        ]

        return gold_rows, pred_rows, ledger, fault_manifest, fault_preds

    def test_end_to_end_cli_smoke_pass_and_adversarial_fail(self) -> None:
        gold_rows, pred_rows, ledger, fault_manifest, fault_preds = self._synthesize_smoke_bundle()
        self.assertEqual(len(gold_rows), 180)

        # Build A8/A9 run B with renamed group IDs & reversed functions lists (invariant partition!)
        pred_rows_renamed: list[dict[str, Any]] = []
        for p in pred_rows:
            p2 = deepcopy(p)
            new_g: dict[str, Any] = {}
            for ak, gv in p2["groups"].items():
                if isinstance(gv, str):
                    new_g[ak] = f"runB_{gv}"
                elif isinstance(gv, list):
                    # Reverse both value list and group list in lockstep!
                    p2["attributes"][ak] = list(reversed(p2["attributes"][ak]))
                    new_g[ak] = [f"runB_{x}" for x in reversed(gv)]
            p2["groups"] = new_g
            pred_rows_renamed.append(p2)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            gold_p = td_p / "gold_v3.jsonl"
            pred_p = td_p / "preds.jsonl"
            pred_b_p = td_p / "preds_run_b.jsonl"
            ids_p = td_p / "expected_ids.json"
            ledger_p = td_p / "ledger.json"
            fault_m_p = td_p / "faults.json"
            fault_p_p = td_p / "fault_preds.jsonl"
            out_json = td_p / "report.json"
            out_md = td_p / "report.md"
            out_pend = td_p / "pending.json"

            gold_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in gold_rows) + "\n", encoding="utf-8")
            pred_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in pred_rows) + "\n", encoding="utf-8")
            pred_b_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in pred_rows_renamed) + "\n", encoding="utf-8")
            ids_p.write_text(json.dumps([r["record_id"] for r in gold_rows], ensure_ascii=False), encoding="utf-8")
            ledger_p.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
            fault_m_p.write_text(json.dumps(fault_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            fault_p_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in fault_preds) + "\n", encoding="utf-8")

            # 1. Clean smoke run -> ALL A1-A11 PASS!
            rc = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(OFFICIAL_CONCEPTS_PATH),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(pred_p),
                    "--a8-run-a",
                    str(pred_p),
                    "--a8-run-b",
                    str(pred_b_p),
                    "--a8-expected-ids",
                    str(ids_p),
                    "--a9-run-a",
                    str(pred_p),
                    "--a9-run-b",
                    str(pred_b_p),
                    "--a9-expected-ids",
                    str(ids_p),
                    "--ledger",
                    str(ledger_p),
                    "--fault-manifest",
                    str(fault_m_p),
                    "--fault-predictions",
                    str(fault_p_p),
                    "--out-json",
                    str(out_json),
                    "--out-md",
                    str(out_md),
                    "--out-pending",
                    str(out_pend),
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            md_txt = out_md.read_text(encoding="utf-8")
            pend = json.loads(out_pend.read_text(encoding="utf-8"))

            self.assertEqual(rep["overall_status"], "pass")
            self.assertTrue(rep["manifest_verified"])
            self.assertEqual(rep["lexicon_format"], "official-v3-bundle")
            self.assertEqual(pend, [])
            for g in rep["gates"]:
                self.assertEqual(g["status"], "pass", f"Gate {g['metric']} failed in smoke run: {g}")
                self.assertIn(f"| {g['metric']} | {g['threshold']} | {g['status']} |", md_txt)

            # 2. Adversarial smoke run: inject bare-number dimensions_cm, OOV material, brandless colliding series, wrong merge
            bad_preds = deepcopy(pred_rows)
            # Find first bag record (index 25) and first brandless record (index 20)
            bad_preds[25]["attributes"]["dimensions_cm"] = "25*14"  # missing unit -> A4 invalid_open_value
            bad_preds[25]["attributes"]["material"] = "不存在的虚构材质XYZ"  # OOV
            bad_preds[20]["attributes"]["series"] = "Tourbillon"  # brand=MISSING -> ambiguous_brand_required
            # Force a wrong merge in A6 between two distinct bag styles
            bag_distinct = [p for p in bad_preds[25:50] if p["groups"]["bag_style"] != bad_preds[25]["groups"]["bag_style"]]
            self.assertTrue(bag_distinct)
            bag_distinct[0]["groups"]["bag_style"] = bad_preds[25]["groups"]["bag_style"]

            bad_pred_p = td_p / "bad_preds.jsonl"
            bad_json = td_p / "bad_report.json"
            bad_pend_p = td_p / "bad_pending.json"
            bad_pred_p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in bad_preds) + "\n", encoding="utf-8")

            rc_bad = cli_main(
                [
                    "score",
                    "--lexicon",
                    str(OFFICIAL_CONCEPTS_PATH),
                    "--gold",
                    str(gold_p),
                    "--predictions",
                    str(bad_pred_p),
                    "--out-json",
                    str(bad_json),
                    "--out-pending",
                    str(bad_pend_p),
                ]
            )
            self.assertEqual(rc_bad, 2)
            bad_rep = json.loads(bad_json.read_text(encoding="utf-8"))
            bad_pend = json.loads(bad_pend_p.read_text(encoding="utf-8"))
            self.assertEqual(bad_rep["overall_status"], "fail")
            self.assertEqual(bad_rep["metrics"]["A6"]["status"], "fail")
            self.assertGreaterEqual(bad_rep["metrics"]["A6"]["wrong_merge_groups"], 1)
            reasons = {(x["attr_code"], x["reason"]) for x in bad_pend}
            self.assertIn(("dimensions_cm", "invalid_open_value"), reasons)
            self.assertIn(("material", "oov"), reasons)
            self.assertIn(("series", "ambiguous_brand_required"), reasons)


if __name__ == "__main__":
    unittest.main()
