#!/usr/bin/env python3
"""Automated alignment & consistency checker for /root/attr-public/v3 and ANNOTATION_GUIDE.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None

_TM_SENTINEL = "\uE000"
_PUNCT_MAP = str.maketrans({
    "，": ",", "、": ",", "；": ";", "：": ":", "。": ".",
    "（": "(", "）": ")", "【": "[", "】": "]", "“": '"', "”": '"',
    "「": '"', "」": '"', "‘": "'", "’": "'", "—": "-", "–": "-",
    "－": "-", "−": "-", "•": "·", "・": "·", "∙": "·",
    "／": "/", "＋": "+", "＊": "*", "×": "*",
})
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060]")
_AROUND_PUNCT_RE = re.compile(r"\s*([,;:.()\[\]\"'\-·/+*])\s*")
_BETWEEN_ZH_EN_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])")
_BETWEEN_ZH_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_STANDALONE_TM_RE = re.compile(r"(?<![a-z0-9])\s*tm\s*(?![a-z0-9])")


def normalize_key(text: str, trad_table: dict[int, str] | None = None) -> str:
    if not text:
        return ""
    s = _ZERO_WIDTH_RE.sub("", text).strip()
    s = re.sub(r"\s*™\s*", f" {_TM_SENTINEL} ", s)
    s = unicodedata.normalize("NFKC", s).replace("®", "").lower().translate(_PUNCT_MAP)
    if trad_table:
        s = s.translate(trad_table)
    s = _STANDALONE_TM_RE.sub(f" {_TM_SENTINEL} ", s)
    s = re.sub(rf"\s*{_TM_SENTINEL}\s*", "tm", s)
    s = _AROUND_PUNCT_RE.sub(r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _BETWEEN_ZH_EN_RE.sub("", s)
    s = _BETWEEN_ZH_RE.sub("", s)
    return s


def extract_rule_ids_from_md(text: str) -> set[str]:
    return set(re.findall(r"\b(R[1-9]\.\d+)\b", text))


def is_ancestor(by_id: dict[str, dict], child_id: str, ancestor_id: str) -> bool:
    cur = by_id[child_id].get("parent_concept_id")
    seen = set()
    while cur:
        if cur == ancestor_id:
            return True
        if cur in seen:
            return False
        seen.add(cur)
        cur = by_id.get(cur, {}).get("parent_concept_id")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Check alignment across conventions_v3, lexicon JSONs, truth_schema, and annotation guide.")
    ap.add_argument("--public-dir", default="/root/attr-public/v3", help="Public lexicon v3 directory")
    ap.add_argument("--guide", default=None, help="Optional ANNOTATION_GUIDE.md path to check rule parity")
    args = ap.parse_args()

    pub = Path(args.public_dir)
    manifest = json.loads((pub / "manifest.json").read_text(encoding="utf-8"))
    concepts_doc = json.loads((pub / "concepts.json").read_text(encoding="utf-8"))
    open_doc = json.loads((pub / "open_value_rules.json").read_text(encoding="utf-8"))
    rules_doc = json.loads((pub / "normalization_and_rules.json").read_text(encoding="utf-8"))
    trad_map = rules_doc.get("normalization_algorithm", {}).get("trad_to_simp_map") or {}
    trad_table = str.maketrans({str(k): str(v) for k, v in trad_map.items()})
    conv_md = (pub / "conventions_v3.md").read_text(encoding="utf-8")

    errors: list[str] = []
    checks: list[str] = []

    # 1. Manifest SHA-256 verification (must include truth_schema_v3.json)
    manifest_files = manifest.get("files", {})
    if "truth_schema_v3.json" not in manifest_files:
        errors.append("manifest.json missing truth_schema_v3.json in files")
    for fname, meta in manifest_files.items():
        fp = pub / fname
        if not fp.is_file():
            errors.append(f"Manifest listed missing file: {fname}")
            continue
        actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
        if actual_sha != meta["sha256"]:
            errors.append(f"SHA mismatch for {fname}: expected {meta['sha256']} got {actual_sha}")
    checks.append(f"manifest_sha256({len(manifest_files)} files)")

    # 2. Zero-leakage check across all files in public dir
    # Allow JSON Schema meta-schema URI inside truth_schema_v3.json $schema field only.
    schema_meta_uri_re = re.compile(r'"\$schema"\s*:\s*"https://json-schema\.org/draft/2020-12/schema"')
    leak_patterns = [
        ("record_id", re.compile(r"\brec_[0-9a-f]{8,}\b")),
        ("url_image", re.compile(r"https?://|\boss\.leixiaoan\b")),
        ("legacy_fields", re.compile(r'"(?:gold_value|acceptable_values|acceptable_categories|item_synonyms|hit_count)"')),
    ]
    for p in sorted(pub.iterdir()):
        if p.is_file() and p.name != "check_alignment.py":
            txt = p.read_text(encoding="utf-8")
            if p.name == "truth_schema_v3.json":
                txt = schema_meta_uri_re.sub('"$schema": "<meta>"', txt)
            for lname, lre in leak_patterns:
                m = lre.search(txt)
                if m:
                    errors.append(f"Leak pattern {lname} matched in {p.name}: {m.group(0)}")
    checks.append("zero_leakage_scan")

    # 3. Rule ID parity across normalization_and_rules.json, conventions_v3.md, concepts, open_rules, and GUIDE
    registry_ids = {r["rule_id"] for r in rules_doc["rules"]}
    conv_ids = extract_rule_ids_from_md(conv_md)
    conv_strict_defs = set(re.findall(r"\*\*\[(R[1-9]\.\d+)\]", conv_md))
    if registry_ids != conv_strict_defs:
        errors.append(
            f"Rule definition mismatch rules vs conventions_v3 defs: "
            f"only_in_registry={sorted(registry_ids - conv_strict_defs)}, only_in_conv={sorted(conv_strict_defs - registry_ids)}"
        )
    if registry_ids != conv_ids:
        errors.append(
            f"Rule mention mismatch rules vs conventions_v3: diff={sorted(registry_ids ^ conv_ids)}"
        )

    for c in concepts_doc["concepts"]:
        for rref in c.get("rule_refs", []):
            if rref not in registry_ids:
                errors.append(f"Concept {c['concept_id']} references unknown rule {rref}")
    for oa, oinfo in open_doc["open_attributes"].items():
        for rref in oinfo.get("rule_refs", []):
            if rref not in registry_ids:
                errors.append(f"Open attr {oa} references unknown rule {rref}")

    if args.guide:
        guide_txt = Path(args.guide).read_text(encoding="utf-8")
        guide_ids = extract_rule_ids_from_md(guide_txt)
        if guide_ids != registry_ids:
            errors.append(
                f"GUIDE rule parity mismatch: missing_in_guide={sorted(registry_ids - guide_ids)}, extra_in_guide={sorted(guide_ids - registry_ids)}"
            )
        checks.append(f"guide_rule_parity({len(guide_ids)} rules)")
    checks.append(f"appendix_rule_parity({len(registry_ids)} rules)")

    # 4. Open attributes MUST NOT be enumerated in concepts.json
    concepts = concepts_doc["concepts"]
    by_id = {c["concept_id"]: c for c in concepts}
    open_attrs = set(open_doc["open_attributes"].keys())
    enumerated_attrs = {a for c in concepts for a in c["applicable_attrs"]}
    overlap_open = open_attrs & enumerated_attrs
    if overlap_open:
        errors.append(f"Open attributes erroneously enumerated in concepts.json: {sorted(overlap_open)}")
    checks.append(f"open_attrs_not_in_concepts({len(open_attrs)} attrs)")

    # 5. Color (16), dial_color (18, no 贝母/满钻/密镶钻, expanded 盘/表盘), hardware_color mapping, style counts (11, 7, 18, 7, 8)
    colors = [c for c in concepts if "color" in c["applicable_attrs"]]
    rule_r51 = next(r for r in rules_doc["rules"] if r["rule_id"] == "R5.1")
    expected_colors = rule_r51["params"]["colors_16"]
    actual_colors = [c["canonical_name"] for c in colors]
    if len(colors) != 16 or set(actual_colors) != set(expected_colors):
        errors.append(f"Color class mismatch: expected 16 {expected_colors}, got {actual_colors}")
    for c in colors:
        syns_set = set(c.get("synonyms", []))
        base_stem = c["canonical_name"].removesuffix("色") if c["canonical_name"] != "玫瑰金色" else "玫瑰金"
        if "拼" not in c["canonical_name"]:
            for suffix in ("盘", "表盘"):
                if f"{c['canonical_name']}{suffix}" not in syns_set and f"{base_stem}{suffix}" not in syns_set:
                    errors.append(f"dial_color {c['concept_id']} missing {suffix} expansion")

    dial_colors = [c for c in concepts if "dial_color" in c["applicable_attrs"]]
    dial_names = {c["canonical_name"] for c in dial_colors}
    if len(dial_colors) != 18 or dial_names & {"贝母", "满钻", "密镶钻"}:
        errors.append(f"dial_color must be 18 (16 colors + 镂空 + 图案, no 贝母/满钻/密镶钻), got {sorted(dial_names)}")
    if {"镂空", "图案"} - dial_names:
        errors.append("dial_color missing 镂空 or 图案")

    hw_colors = [c for c in concepts if "hardware_color" in c["applicable_attrs"]]
    color_ids = {c["concept_id"] for c in colors}
    for hc in hw_colors:
        mc = hc.get("maps_to_color_concept_id")
        if hc["canonical_name"] != "无金属" and mc not in color_ids:
            errors.append(f"hardware_color {hc['concept_id']} missing valid maps_to_color_concept_id={mc}")

    rule_r54 = next(r for r in rules_doc["rules"] if r["rule_id"] == "R5.4")
    expected_style_counts = rule_r54["params"]["style_counts"]
    for sattr, exp_cnt in expected_style_counts.items():
        sc = [c for c in concepts if sattr in c["applicable_attrs"]]
        if len(sc) != exp_cnt:
            errors.append(f"Style {sattr} count mismatch: expected {exp_cnt}, got {len(sc)}")
        if sattr == "shoe_style" and "休闲鞋" in [c["canonical_name"] for c in sc]:
            errors.append("shoe_style must NOT include 休闲鞋 as canonical")
    checks.append("appendix_s5_color_hw_style_counts")

    # 6. Jewelry non-precious material alignment with bags and accessories
    bag_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "箱包" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    acc_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "配饰" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    jew_non_precious = {
        c["concept_id"]
        for c in concepts
        if "material" in c["applicable_attrs"]
        and "首饰/饰品" in c["attr_category_scope"].get("material", [])
        and c["coarse_category"] not in {"贵金属", "银"}
    }
    if not (bag_non_precious == acc_non_precious == jew_non_precious):
        errors.append(
            f"Jewelry/Bag/Accessory non-precious material alignment diff: "
            f"bag-jew={bag_non_precious - jew_non_precious}, jew-acc={jew_non_precious - acc_non_precious}"
        )
    checks.append(f"jewelry_non_precious_alignment({len(jew_non_precious)} shared concepts)")

    # 7. Hierarchy edges & upward-collapse taxonomy checks
    edge_pairs = {(e["child_concept_id"], e["parent_concept_id"]) for e in concepts_doc["hierarchy_edges"]}
    concept_pairs = {(c["concept_id"], c["parent_concept_id"]) for c in concepts if c.get("parent_concept_id")}
    if edge_pairs != concept_pairs:
        errors.append(f"hierarchy_edges mismatch parent_concept_id pointers: {len(edge_pairs ^ concept_pairs)} diffs")
    for c in concepts:
        if is_ancestor(by_id, c["concept_id"], c["concept_id"]):
            errors.append(f"Hierarchy cycle at {c['concept_id']}")
    for child, anc in [
        ("mat_316l_steel", "mat_stainless_steel"),
        ("mat_904l_steel", "mat_stainless_steel"),
        ("mov_automatic", "mov_mechanical"),
        ("mov_manual", "mov_mechanical"),
        ("mat_calfskin", "mat_cowhide"),
        ("mat_calfskin", "mat_leather"),
        ("mat_merino", "mat_wool"),
        ("mat_18k_rose_gold", "mat_rose_gold_generic"),
        ("mat_pt950", "mat_platinum"),
        ("crystal_sapphire_arunic", "crystal_sapphire"),
    ]:
        if not is_ancestor(by_id, child, anc):
            errors.append(f"Expected hierarchy {child} -> ... -> {anc} missing")
    checks.append(f"hierarchy_acyclic_and_probes({len(edge_pairs)} edges)")

    # 8. Series scope & lookup uniqueness across ALL synonym_entries + R6.3/dirty checks
    global_series_keys: dict[str, str] = {}
    all_series_by_key: dict[str, list[dict]] = defaultdict(list)
    for c in concepts:
        if c["applicable_attrs"] == ["series"]:
            nk_can = normalize_key(c["canonical_name"], trad_table=trad_table)
            for se in c.get("synonym_entries", []):
                nk = se["normalized_key"]
                all_series_by_key[nk].append(c)
                if c["export_global_key"]:
                    if c["requires_brand_scope"]:
                        errors.append(f"Series {c['concept_id']} has both export_global_key and requires_brand_scope")
                    if nk in global_series_keys and global_series_keys[nk] != c["concept_id"]:
                        errors.append(f"Global series key collision on {nk}: {global_series_keys[nk]} vs {c['concept_id']}")
                    global_series_keys[nk] = c["concept_id"]
            if c["export_global_key"] and not nk_can:
                errors.append(f"Empty canonical key on series {c['concept_id']}")
    for nk, cs in all_series_by_key.items():
        brands_for_nk = {tuple(c.get("brand_scope") or []) for c in cs}
        if len(brands_for_nk) > 1 and any(not c["requires_brand_scope"] for c in cs):
            errors.append(f"Cross-brand colliding series key {nk!r} must have requires_brand_scope=True on all entries")
    assert "series_tiffany_soleste" in by_id and by_id["series_tiffany_soleste"]["canonical_name"] in ("SOLESTE", "Soleste"), "Tiffany Soleste missing"
    assert "series_dior_diorama" in by_id and "series_dior_diorever" in by_id, "Diorama/Diorever intact check failed"
    assert "series_bvlgari_bvlgari bvlgari" not in by_id and any(c["canonical_name"].upper() == "BVLGARI BVLGARI" for c in by_id.values()), "BVLGARI BVLGARI intact check failed"
    assert any(c["canonical_name"] == "24/24" for c in by_id.values()), "Hermes 24/24 intact check failed"
    assert any(c["canonical_name"].upper() == "SL/10" for c in by_id.values()), "YSL SL/10 intact check failed"
    if "series_saint_laurent_south" in by_id and "north" in [se["normalized_key"] for se in by_id["series_saint_laurent_south"]["synonym_entries"]]:
        errors.append("series_saint_laurent_south still contains north synonym")
    checks.append(f"series_scope_and_r6_safeguards({len(global_series_keys)} global keys)")

    # 9. open_value_rules.json synthetic validation vectors (v3.0.1 fixes)
    oa = open_doc["open_attributes"]
    regex_vectors = [
        ("case_diameter_mm", "32.5x24mm", True),
        ("case_diameter_mm", "32.5*24mm", True),
        ("dimensions_cm", "25 x 14 x 9 cm", True),
        ("dimensions_cm", "24寸", True),
        ("ring_or_size", "12 号", True),
        ("ring_or_size", "45 cm", True),
        ("model_code", "126610ln-0001", True),
        ("model_code", "00", False),
        ("model_code", "0.00", False),
        ("model_code", "0-0", False),
    ]
    for attr, sample, exp in regex_vectors:
        pat = re.compile(oa[attr]["validation_regex"], re.I)
        got = bool(pat.match(sample.strip().lower()))
        if got != exp:
            errors.append(f"Open value regex check failed for {attr} sample={sample!r}: expected {exp} got {got}")
    checks.append(f"open_value_regex_vectors({len(regex_vectors)} cases)")

    # 10. truth_schema_v3.json Draft 2020-12 & MISSING slot oneOf verification
    schema_path = pub / "truth_schema_v3.json"
    if not schema_path.is_file():
        errors.append("truth_schema_v3.json missing from public dir")
    elif jsonschema is not None:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        val = jsonschema.Draft202012Validator(schema)
        probe_doc = {
            "schema_version": "3.0.0",
            "record_id": "rec_00000000",
            "dataset_name": "xbiao_watch_products",
            "is_hard_negative": False,
            "category": {"status": "ok", "concept_id": "cat_watch", "text_evidences": [], "image_evidences": []},
            "attributes": {
                "brand": {"status": "ok", "concept_id": "brand_rolex", "text_evidences": [], "image_evidences": []},
                "bezel_material": {"status": "MISSING", "text_evidences": [], "image_evidences": [], "missing_reason": "未提及"},
                "functions": {"status": "无法判定", "text_evidences": [], "image_evidences": []},
                "series_null": {"status": "MISSING", "concept_id": None, "text_evidences": [], "image_evidences": []},
                "model_code_null": {"status": "MISSING", "canonical_value": None, "text_evidences": [], "image_evidences": []},
            },
        }
        serrs = list(val.iter_errors(probe_doc))
        if serrs:
            errors.append(f"truth_schema_v3.json probe validation failed: {serrs[0].message}")

        # Probe attribute->part constraints and is_disputed_visual->bbox_norm requirement
        dummy_sha = "0" * 64
        valid_bag = {
            "schema_version": "3.0.0",
            "record_id": "rec_00000001",
            "dataset_name": "lxa_market_products",
            "is_hard_negative": False,
            "category": {
                "status": "ok",
                "concept_id": "cat_bag",
                "text_evidences": [],
                "image_evidences": [{"image_index": 0, "image_sha256": dummy_sha, "part": "overall"}],
            },
            "attributes": {
                "color": {
                    "status": "ok",
                    "concept_id": "color_black",
                    "text_evidences": [],
                    "image_evidences": [{"image_index": 0, "image_sha256": dummy_sha, "part": "bag_body"}],
                },
                "hardware_color": {
                    "status": "ok",
                    "concept_id": "hw_gold",
                    "text_evidences": [],
                    "image_evidences": [
                        {
                            "image_index": 0,
                            "image_sha256": dummy_sha,
                            "part": "hardware",
                            "is_disputed_visual": True,
                            "bbox_norm": [0.2, 0.3, 0.5, 0.6],
                        }
                    ],
                },
            },
        }
        bag_errs = list(val.iter_errors(valid_bag))
        if bag_errs:
            errors.append(f"truth_schema_v3.json valid bag probe failed: {bag_errs[0].message}")

        # Negative probes that schema MUST reject
        neg_probes = []
        # Swapped parts: hardware_color with bag_body, color with hardware
        bad_hw = json.loads(json.dumps(valid_bag))
        bad_hw["attributes"]["hardware_color"]["image_evidences"][0]["part"] = "bag_body"
        neg_probes.append(("hw_wrong_part", bad_hw))

        bad_col = json.loads(json.dumps(valid_bag))
        bad_col["attributes"]["color"]["image_evidences"][0]["part"] = "hardware"
        neg_probes.append(("color_wrong_part", bad_col))

        bad_cross_body = json.loads(json.dumps(valid_bag))
        bad_cross_body["attributes"]["color"]["image_evidences"][0]["part"] = "shoe"
        neg_probes.append(("color_wrong_category_body", bad_cross_body))

        bad_cat_part = json.loads(json.dumps(valid_bag))
        bad_cat_part["category"]["image_evidences"][0]["part"] = "bag_body"
        neg_probes.append(("category_wrong_part", bad_cat_part))

        bad_disputed_no_bbox = json.loads(json.dumps(valid_bag))
        del bad_disputed_no_bbox["attributes"]["hardware_color"]["image_evidences"][0]["bbox_norm"]
        neg_probes.append(("disputed_missing_bbox", bad_disputed_no_bbox))

        bad_slot_shape_on_known_attr = json.loads(json.dumps(valid_bag))
        del bad_slot_shape_on_known_attr["attributes"]["hardware_color"]["status"]
        neg_probes.append(("known_attr_missing_status", bad_slot_shape_on_known_attr))

        for label, probe in neg_probes:
            if not list(val.iter_errors(probe)):
                errors.append(f"truth_schema_v3.json failed to reject invalid probe: {label}")
        checks.append("truth_schema_draft202012_oneOf_parts_bbox")

    # 11. R9.1 synthetic test vectors
    for tv in rules_doc["normalization_algorithm"]["test_vectors"]:
        eq = normalize_key(tv["a"], trad_table=trad_table) == normalize_key(tv["b"], trad_table=trad_table)
        if eq != tv["expected_equal"]:
            errors.append(f"R9.1 vector failed: {tv} got {eq}")
    checks.append(f"r9_1_vectors({len(rules_doc['normalization_algorithm']['test_vectors'])} cases)")

    print("ALIGNMENT CHECKS:", ", ".join(checks))
    if errors:
        print(f"FAILED ({len(errors)} errors):")
        for e in errors[:50]:
            print("  -", e)
        return 1
    print("PASSED (0 errors)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
