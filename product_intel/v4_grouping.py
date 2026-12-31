"""CPU-only M2 five-class per-atom normalization, keying, and scoped nickname resolution.

Implements M2 design §§4.1–4.3 and reviewer directives:
1. Five-class deterministic per-atom keying (`coarse`, `specific`, `entity`/`identifier`,
   `measure`, `multi_atomic`) with `[attr_code, ordered_parents, value_type, payload]`
   natural keys and full SHA-256 `group_code`.
2. Equivalence boundary (Reviewer #1):
   - When M1 already matched a valid 3.0.7 concept, map to its 3.0.8 representative ID
     ONLY for `groups`, NEVER overwriting `attributes[code].value`.
   - When an M2 approved rule fills a previously missing/OOV slot, mark the slot with
     `m2RuleFilled=True`, `m2RuleId`, `m2RuleKind`, `m2Source="approved_rule"` so A2
     regression can report M1-original vs M2-rule-filled slots separately.
3. Scoped nickname resolution & dual-slot matching (§4.2):
   - Lookup by `(attr_code -> verified brand -> applicable category/fields -> exact normalized surface)`.
   - Same surface in bound title/name/series fields can independently populate BOTH a style
     slot and a brand-scoped series slot, each keeping its own verbatim evidence.
   - Missing or conflicting (`unverifiable`) brand NEVER fills `series` or any brand-scoped slot.
4. Unique alias key boundary (Reviewer #2):
   - If an OOV atom matches an approved rule's `(attr_code, alias_scope_key, normalized_surface)`
     whose narrowing conditions (`applicableCategories` / `allowedFields`) are NOT satisfied,
     retain evidence ONLY in `oovEvidences` and do NOT attach it to a pending alias/group.
   - Brand-scoped aliases pointing to unscoped shared groups (`group.scope_key == ""`) are legal.
5. Zero hardcoded domain vocabulary: all concepts, scopes, equivalences, units, and rules
   come strictly from the compiled V4 profile and M2 release snapshot.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Any, Mapping

from product_intel.parsers import normalize_alias_key
from product_intel.v4_m2_release import (
    CompiledApprovedRule,
    CompiledM2Release,
    build_natural_key_and_group_code,
    format_scope_key,
)
from product_intel.v4_parsers import (
    _format_decimal,
    _to_decimal,
    nfkc_clean,
    parse_decimal_measure,
)
from product_intel.v4_profile import CompiledBranch, CompiledV4Profile
from product_intel.v4_visual_admission import check_visual_admission
from product_intel.v4_visual_completion import decide_visual_slot
from product_intel.v4_visual_config import validate_visual_release


# Purely structural alphanumeric grade/fineness/alloy/karat/generation token regex (zero domain words)
_PROTECTED_TOKEN_RE = re.compile(
    r"(?<![a-z0-9])(?:\d+(?:\.\d+)?[a-z]{1,2}|[a-z]{1,3}\d{2,4}[a-z]?|\d{3,4}[a-z]?)(?![a-z0-9])",
    re.IGNORECASE,
)
_YEAR_4_RE = re.compile(r"^((?:19|20)\d{2})\s*年?$")
_RING_NUM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:号|码)?$")
_LENGTH_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米|寸|英寸|in)$", re.IGNORECASE)
_UNIT_CANON_MAP = {
    "厘米": "cm",
    "毫米": "mm",
    "米": "m",
    "小时": "h",
    "hr": "h",
    "hrs": "h",
    "英寸": "英寸",
    "in": "in",
}


def _ascii_boundary_ok(haystack: str, start: int, end: int) -> bool:
    if start > 0 and haystack[start - 1].isascii() and haystack[start - 1].isalnum():
        if haystack[start].isascii() and haystack[start].isalnum():
            return False
    if end < len(haystack) and haystack[end].isascii() and haystack[end].isalnum():
        if haystack[end - 1].isascii() and haystack[end - 1].isalnum():
            return False
    return True


def extract_protected_tokens(
    text: str,
    *,
    extra_res: tuple[re.Pattern[str], ...] = (),
) -> frozenset[str]:
    """Extract structural grade/fineness/alloy/generation tokens from normalized text."""
    s = nfkc_clean(text).casefold()
    if not s:
        return frozenset()
    found: set[str] = {m.group(0).casefold() for m in _PROTECTED_TOKEN_RE.finditer(s)}
    for rx in extra_res:
        for m in rx.finditer(s):
            tok = m.group(0).strip().casefold()
            if tok:
                found.add(tok)
    return frozenset(found)


def normalize_oov_evidence_surface(
    ev: Mapping[str, Any],
    *,
    lexicon: Any,
    attr_code: str,
) -> str:
    """Compute canonical R9.1 normalized surface for an OOV evidence entry via `lexicon.normalize`."""
    raw_ns = str(ev.get("normalizedSurface") or "").strip()
    raw_val = str(ev.get("rawValue") or ev.get("span") or "").strip()
    src = raw_ns or raw_val
    if not src:
        return ""
    return lexicon.normalize(src, attr_code=attr_code)


def _passes_protected_feature_guard(
    *,
    attr_code: str,
    granularity: str,
    raw_surface: str,
    target_concept_id: str,
    m2_release: CompiledM2Release,
    extra_res: tuple[re.Pattern[str], ...] = (),
) -> bool:
    """Guard against collapsing distinct specific grades/finenesses or hierarchy levels."""
    if granularity not in ("specific", "composite"):
        return True
    lex = m2_release.lexicon
    target_ent = m2_release.resolve_concept(target_concept_id)
    if target_ent is None:
        return False

    # 1. Check whether raw_surface directly resolves to a hierarchically related distinct concept
    raw_hit = lex.lookup(attr_code, raw_surface)
    if raw_hit.matched and raw_hit.concept_id:
        raw_rep = m2_release.resolve_representative_concept_id(raw_hit.concept_id)
        if raw_rep and raw_rep != target_concept_id and lex.are_hierarchically_related(raw_rep, target_concept_id):
            return False

    # 2. Structural protected token check: do not silently drop a grade/purity/alloy token absent from target
    surf_toks = extract_protected_tokens(raw_surface, extra_res=extra_res)
    if surf_toks:
        target_toks: set[str] = set(extract_protected_tokens(target_ent.canonical_label, extra_res=extra_res))
        for sf in target_ent.surfaces:
            target_toks.update(extract_protected_tokens(sf, extra_res=extra_res))
        if not surf_toks.issubset(target_toks):
            return False
    return True


def _topological_attr_order(attrs: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    """Order attributes so parent attributes in `scopeAttrCodes` are processed before children."""
    by_code = {str(a["code"]): a for a in attrs}
    visited: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def _visit(code: str) -> None:
        if code in visited:
            return
        visited.add(code)
        attr = by_code.get(code)
        if attr is None:
            return
        for parent in attr.get("scopeAttrCodes") or []:
            p_code = str(parent).strip()
            if p_code in by_code and p_code not in visited:
                _visit(p_code)
        ordered.append(attr)

    for priority_code in ("category", "brand"):
        if priority_code in by_code:
            _visit(priority_code)
    for a in attrs:
        _visit(str(a["code"]))
    return ordered


def _attr_granularity(attr: dict[str, Any]) -> str:
    gc = attr.get("groupingConfig") or {}
    gran = str(gc.get("granularity") or "").strip().lower()
    if gran:
        return gran
    if attr.get("multiValue"):
        return "multi_atomic"
    vt = str(attr.get("valueType") or "text").strip().lower()
    if vt == "identifier":
        return "identifier"
    if vt == "numeric":
        return "measure"
    if vt == "composite":
        return "specific"
    return "coarse"


def _canonicalize_measure_or_open(
    *,
    attr: dict[str, Any],
    raw_val: str,
    parsed_value: Any,
    m2_release: CompiledM2Release,
    compiled_parse: Any = None,
) -> tuple[Any, str, str] | None:
    """Return `(canonical_payload, canonical_display, alias_norm_key)` for open/measure/identifier attrs, or None if invalid."""
    code = str(attr["code"])
    gran = _attr_granularity(attr)
    pcfg = attr.get("parseConfig") or {}
    mk = str(pcfg.get("measureKind") or "").strip().lower()
    lex = m2_release.lexicon

    # Identifier class (model_code, movement_model): preserve leading zeros, hyphens, alphanumeric, segments
    if gran == "identifier" or str(attr.get("valueType") or "").lower() == "identifier":
        clean_v = nfkc_clean(raw_val)
        if not clean_v:
            return None
        norm_v = lex.normalize(clean_v, attr_code=code)
        if not norm_v:
            return None
        open_rule = lex.open_value_rules.get(code)
        if open_rule is not None and not open_rule.validation_regex.match(norm_v):
            return None
        return norm_v, clean_v, norm_v

    # Measure class: scalar / multi_axis with Decimal precision & unit provenance
    if mk in ("scalar", "multi_axis") or str(attr.get("valueType") or "").lower() == "numeric":
        pv = parsed_value if (isinstance(parsed_value, dict) and parsed_value.get("axes") and parsed_value.get("unit")) else None
        if pv is None:
            reparsed = parse_decimal_measure(raw_val, pcfg, compiled_parse=compiled_parse)
            if reparsed.get("status") != "ok" or not isinstance(reparsed.get("parsedValue"), dict):
                return None
            pv = reparsed["parsedValue"]
        axes_raw = pv.get("axes") or []
        unit_raw = str(pv.get("unit") or "").strip()
        if not axes_raw or not unit_raw:
            return None
        norm_axes: list[str] = []
        for ax in axes_raw:
            dv = _to_decimal(str(ax))
            if dv is None:
                return None
            norm_axes.append(_format_decimal(dv))
        u_low = unit_raw.casefold()
        canon_unit = _UNIT_CANON_MAP.get(u_low, unit_raw.casefold() if unit_raw.isascii() else unit_raw)
        axis_names = [str(a) for a in (pv.get("axisNames") or [])]
        if len(axis_names) != len(norm_axes):
            axis_names = [f"axis_{i}" for i in range(len(norm_axes))]
        # Deterministic structured payload preserving dimension, all axes, axis order, axis roles, and canonical unit
        payload = {
            "kind": "measure",
            "axes": norm_axes,
            "axisNames": axis_names,
            "unit": canon_unit,
        }
        canon_disp = f"{'*'.join(norm_axes)}{canon_unit}"
        # Keep alias_key strictly 1-to-1 with canonical_payload (including axis roles when multi-axis or named)
        if len(norm_axes) == 1 and axis_names == ["value"]:
            alias_key = lex.normalize(canon_disp, attr_code=code)
        else:
            role_sig = "*".join(f"{an}={ax}" for an, ax in zip(axis_names, norm_axes))
            alias_key = f"{role_sig}|{canon_unit}"
        return payload, canon_disp, alias_key

    # Pattern open measure attrs (season_year, season, ring_or_size)
    clean_v = nfkc_clean(raw_val)
    if not clean_v:
        return None
    norm_v = lex.normalize(clean_v, attr_code=code)
    if not norm_v:
        return None
    open_rule = lex.open_value_rules.get(code)
    if open_rule is not None and not open_rule.validation_regex.match(norm_v):
        return None

    # Year normalization ("2024年" == "2024")
    m_yr = _YEAR_4_RE.match(norm_v)
    if m_yr and (code == "season_year" or mk == "pattern"):
        yr_str = m_yr.group(1)
        return {"kind": "pattern", "value": yr_str}, yr_str, yr_str

    # Length with unit (e.g. necklace/bracelet "45.0cm" -> "45cm")
    m_len = _LENGTH_MEASURE_RE.match(norm_v)
    if m_len:
        dv = _to_decimal(m_len.group(1))
        if dv is not None:
            num_s = _format_decimal(dv)
            u_low = m_len.group(2).casefold()
            canon_u = _UNIT_CANON_MAP.get(u_low, u_low)
            disp = f"{num_s}{canon_u}"
            return {"kind": "measure", "axes": [num_s], "axisNames": ["length"], "unit": canon_u}, disp, disp

    # Ring size number ("12号" == "12")
    if code == "ring_or_size":
        m_ring = _RING_NUM_RE.match(norm_v)
        if m_ring:
            dv = _to_decimal(m_ring.group(1))
            if dv is not None:
                num_s = _format_decimal(dv)
                return {"kind": "ring_size", "value": num_s}, f"{num_s}号", num_s

    return {"kind": "pattern", "value": norm_v}, clean_v, norm_v


def _build_concept_group_entry(
    *,
    attr_code: str,
    granularity: str,
    ordered_parents: tuple[tuple[str, str], ...],
    rep_concept_id: str,
    canonical_name: str,
    alias_scope_key: str,
    raw_alias: str,
    normalized_alias: str,
    rule_id: str | None = None,
    rule_kind: str = "official",
    declared_in_release_id: str | None = None,
    alias_declared_in_release_id: str | None = None,
    atom_value: str | None = None,
) -> dict[str, Any]:
    val_type = "coarse" if granularity == "coarse" else "concept"
    group_scope_key = format_scope_key(ordered_parents)
    nk_json, group_code = build_natural_key_and_group_code(
        attr_code=attr_code,
        ordered_parents=ordered_parents,
        value_type=val_type,
        canonical_payload=rep_concept_id,
    )
    entry: dict[str, Any] = {
        "attrCode": attr_code,
        "scopeKey": group_scope_key,
        "groupCode": group_code,
        "naturalKeyJson": nk_json,
        "valueType": val_type,
        "targetConceptId": rep_concept_id,
        "canonicalName": canonical_name,
        "status": "active",
        "isPendingOov": False,
        "aliasScopeKey": alias_scope_key,
        "rawAlias": raw_alias,
        "normalizedAlias": normalized_alias,
        "ruleId": rule_id,
        "ruleKind": rule_kind,
        "declaredInReleaseId": declared_in_release_id,
        "aliasDeclaredInReleaseId": alias_declared_in_release_id if alias_declared_in_release_id is not None else declared_in_release_id,
    }
    if atom_value is not None:
        entry["value"] = atom_value
    return entry


def _effective_group_representative(
    release: CompiledM2Release,
    attr_code: str,
    concept_id: str | None,
) -> tuple[str, str] | None:
    """Resolve canonical grouping `(rep_concept_id, canonical_label)` for `attr_code`."""
    if not concept_id:
        return None
    lex = release.lexicon
    retired = getattr(lex, "retired_concept_ids", frozenset()) or frozenset()
    if concept_id in retired:
        return None
    rep_ent = release.resolve_concept(concept_id)
    if rep_ent is None or rep_ent.concept_id in retired:
        return None
    if rep_ent.concept_id in lex.concepts:
        mapped_cid, _ = lex._canonical_output_for(attr_code, rep_ent.concept_id)
        if mapped_cid != rep_ent.concept_id:
            if mapped_cid in retired:
                return None
            mapped_ent = release.resolve_concept(mapped_cid)
            if mapped_ent is None or mapped_ent.concept_id in retired:
                return None
            rep_ent = mapped_ent
    return rep_ent.concept_id, rep_ent.canonical_label


def _official_scalar_group(release, code, granularity, parents, representative, surface, normalized):
    group = _build_concept_group_entry(
        attr_code=code, granularity=granularity, ordered_parents=parents,
        rep_concept_id=representative.concept_id, canonical_name=representative.canonical_label,
        alias_scope_key=format_scope_key(parents), raw_alias=surface, normalized_alias=normalized,
        rule_kind="official",
    )
    if release.is_declared_group(code, group["scopeKey"], group["groupCode"]):
        group["declaredInReleaseId"] = release.release_id
    return group


def _build_open_group_entry(
    *,
    attr_code: str,
    ordered_parents: tuple[tuple[str, str], ...],
    canonical_payload: Any,
    canonical_name: str,
    normalized_alias: str,
    atom_value: str | None = None,
) -> dict[str, Any]:
    group_scope_key = format_scope_key(ordered_parents)
    nk_json, group_code = build_natural_key_and_group_code(
        attr_code=attr_code,
        ordered_parents=ordered_parents,
        value_type="exact_open",
        canonical_payload=canonical_payload,
    )
    entry: dict[str, Any] = {
        "attrCode": attr_code,
        "scopeKey": group_scope_key,
        "groupCode": group_code,
        "naturalKeyJson": nk_json,
        "valueType": "exact_open",
        "targetConceptId": None,
        "canonicalName": canonical_name,
        "status": "active",
        "isPendingOov": False,
        "aliasScopeKey": group_scope_key,
        # Open syntax records ONLY canonical normalized surface in aliases (M2 design §3)
        "rawAlias": canonical_name,
        "normalizedAlias": normalized_alias,
        "ruleId": None,
        "ruleKind": "open_syntax",
        "declaredInReleaseId": None,
    }
    if atom_value is not None:
        entry["value"] = atom_value
    return entry


def _build_pending_oov_group_entry(
    *,
    attr_code: str,
    ordered_parents: tuple[tuple[str, str], ...],
    raw_value: str,
    normalized_surface: str,
    atom_value: str | None = None,
) -> dict[str, Any]:
    group_scope_key = format_scope_key(ordered_parents)
    nk_json, group_code = build_natural_key_and_group_code(
        attr_code=attr_code,
        ordered_parents=ordered_parents,
        value_type="pending_raw",
        canonical_payload=normalized_surface,
    )
    entry: dict[str, Any] = {
        "attrCode": attr_code,
        "scopeKey": group_scope_key,
        "groupCode": group_code,
        "naturalKeyJson": nk_json,
        "valueType": "pending_raw",
        "targetConceptId": None,
        "canonicalName": raw_value,
        "status": "pending",
        "isPendingOov": True,
        "aliasScopeKey": group_scope_key,
        "rawAlias": raw_value,
        "normalizedAlias": normalized_surface,
        "ruleId": None,
        "ruleKind": "pending_oov",
        "declaredInReleaseId": None,
    }
    if atom_value is not None:
        entry["value"] = atom_value
    return entry


def _find_brand_spans_in_norm_text(norm_text: str, brand_surfs_norm: tuple[str, ...]) -> list[tuple[int, int]]:
    if not norm_text or not brand_surfs_norm:
        return []
    spans: list[tuple[int, int]] = []
    for bs in brand_surfs_norm:
        if len(bs) < 2 or bs not in norm_text:
            continue
        pos = norm_text.find(bs)
        while pos >= 0:
            end = pos + len(bs)
            if _ascii_boundary_ok(norm_text, pos, end):
                spans.append((pos, end))
            pos = norm_text.find(bs, pos + 1)
    return spans


def _overlaps_any_span(span: tuple[int, int], blocked: list[tuple[int, int]]) -> bool:
    s0, e0 = span
    for s1, e1 in blocked:
        if s0 < e1 and s1 < e0:
            return True
    return False


def _contained_in_any_span(span: tuple[int, int], containers: list[tuple[int, int]]) -> bool:
    s0, e0 = span
    for s1, e1 in containers:
        if s1 <= s0 and e0 <= e1:
            return True
    return False


def _is_cjk_char(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _strict_short_ascii_boundary_ok(raw_text: str, start: int, end: int) -> bool:
    """For 1-2 char ASCII series rules, forbid matching attached to ASCII alnum OR CJK (e.g. 'V' in 'V领')."""
    if start > 0:
        prev_ch = raw_text[start - 1]
        if (prev_ch.isascii() and prev_ch.isalnum()) or _is_cjk_char(prev_ch):
            return False
    if end < len(raw_text):
        next_ch = raw_text[end]
        if (next_ch.isascii() and next_ch.isalnum()) or _is_cjk_char(next_ch):
            return False
    return True


def _mask_descriptive_text_preserving_len(
    raw_ft: str,
    *,
    fb_cfg: Mapping[str, Any],
    compiled_mask: Any,
    extracted_spans: list[str],
) -> str:
    """Replace masked attribute spans & maskRegexes with equal-length spaces (preserves raw_ft char offsets)."""
    if not raw_ft:
        return ""
    masked = raw_ft
    if compiled_mask is not None:
        for rx in getattr(compiled_mask, "mask_regexes", ()) or ():
            masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
        for rx in getattr(compiled_mask, "mask_terms_res", ()) or ():
            masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
    else:
        for p in fb_cfg.get("maskRegexes") or []:
            ps = str(p).strip()
            if ps:
                masked = re.sub(ps, lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
        for mt in sorted(
            [str(m).strip() for m in (fb_cfg.get("maskTerms") or []) if str(m).strip()],
            key=len,
            reverse=True,
        ):
            masked = re.sub(re.escape(mt), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
    for sp in extracted_spans:
        if sp and len(sp) >= 2:
            masked = re.sub(re.escape(sp), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
    return masked


def _is_cjk_prefix_of_modifier_token(
    raw_ft: str,
    o_start: int,
    o_end: int,
    lex: Any,
    modifier_norm_keys: frozenset[str],
    modifier_single_chars: frozenset[str],
) -> bool:
    """Return True if a CJK series match is a strict prefix/substring of a longer color/material/metal/gemstone word."""
    n = len(raw_ft)
    tok_s = o_start
    while tok_s > 0 and not raw_ft[tok_s - 1].isspace() and raw_ft[tok_s - 1] not in ",，;；/／、()（）[]【】|｜:：\"'“”‘’":
        tok_s -= 1
    tok_e = o_end
    while tok_e < n and not raw_ft[tok_e].isspace() and raw_ft[tok_e] not in ",，;；/／、()（）[]【】|｜:：\"'“”‘’":
        tok_e += 1
    tok = raw_ft[tok_s:tok_e]
    match_len = o_end - o_start
    if len(tok) <= match_len:
        return False
    # 1. Exact enclosing token matches a longer color/material/metal/gemstone lexicon concept (across all categories)
    tok_nk = lex.normalize(tok)
    if tok_nk and tok_nk in modifier_norm_keys:
        return True
    # 2. Local strict-superstring window inside unspaced CJK titles (e.g. "板材琥珀棕墨镜", "18K玫瑰金项链")
    win_left_min = max(tok_s, o_start - 4)
    win_right_max = min(tok_e, o_end + 4)
    for ws in range(win_left_min, o_start + 1):
        for we in range(o_end, win_right_max + 1):
            if (we - ws) <= match_len:
                continue
            sub_nk = lex.normalize(raw_ft[ws:we])
            if sub_nk and sub_nk in modifier_norm_keys:
                return True
    # 3. Match is immediately followed by a single CJK color/material/metal/gemstone head char ending the token (e.g. '琥珀' + '棕')
    if tok_s == o_start and tok_e == o_end + 1:
        tail_ch = raw_ft[o_end]
        if _is_cjk_char(tail_ch):
            tail_nk = lex.normalize(tail_ch)
            if tail_nk and tail_nk in modifier_single_chars:
                return True
    return False


def _scan_approved_rules_in_fields(
    *,
    attr: dict[str, Any],
    category: str,
    brand_rep_cid: str | None,
    brand_is_scoped_attr: bool,
    field_texts: Mapping[str, str],
    scan_fields: list[str],
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile,
    all_listing_text: str,
    text_ctx_fields: set[str] | frozenset[str],
    compiled_parse: Any = None,
    extracted_attrs: Mapping[str, Any] | None = None,
    visual_evidence=None,
    rule_conflicts: dict[str, list[str]] | None = None,
) -> tuple[CompiledApprovedRule, str, str, list[int]] | None:
    """Scan bound primary fields for exact approved rule surfaces (longest-first, non-overlapping).

    Returns `(rule, matched_field, verbatim_span, span_codepoints)` if uniquely matched, else None.
    """
    from product_intel.v4_extractor import _check_part_and_local_context, _fold_fn_for

    code = str(attr["code"])
    gran = _attr_granularity(attr)
    lex = m2_release.lexicon

    # Candidate rule buckets: brand-scoped first (when verified brand present), then unscoped (if attr allows unscoped)
    buckets: list[tuple[str, str]] = []
    if brand_rep_cid:
        if (code, brand_rep_cid) in m2_release.rules_first_char_index:
            buckets.append((code, brand_rep_cid))
    if not brand_is_scoped_attr and (code, "") in m2_release.rules_first_char_index:
        buckets.append((code, ""))
    if not buckets:
        return None

    brand_surfs_norm = lex.brand_surfaces_norm_for(brand_rep_cid) if brand_rep_cid else ()
    extra_pf_res = m2_release.protected_feature_res.get(code, ())
    fold_fn = _fold_fn_for(compiled)
    folded_all_listing = fold_fn(all_listing_text) if fold_fn is not None else all_listing_text
    r65_active = code == "series" and lex.has_r65
    pcfg = attr.get("parseConfig") or {}
    fb_cfg = pcfg.get("fallbackScan") if isinstance(pcfg.get("fallbackScan"), dict) else {}
    cfb = compiled_parse.fallback_scan if compiled_parse is not None else None
    mask_c = cfb.mask_cfg if cfb is not None else None

    # Collect already-extracted spans for maskExtractedAttrs (e.g. color/material/metal/gemstone on `series`!)
    extracted_mask_spans: list[str] = []
    modifier_norm_keys: frozenset[str] = frozenset()
    modifier_single_chars: frozenset[str] = frozenset()
    if code == "series":
        mask_attr_codes = list(fb_cfg.get("maskExtractedAttrs") or [])
        if extracted_attrs and mask_attr_codes:
            seen_msp: set[str] = set()
            for mac in mask_attr_codes:
                mslot = extracted_attrs.get(str(mac))
                if not isinstance(mslot, Mapping) or str(mslot.get("status") or "").lower() != "ok":
                    continue
                for mk in ("span", "rawValue", "value"):
                    mv = mslot.get(mk)
                    if isinstance(mv, str):
                        mvs = mv.strip()
                        if len(mvs) >= 2 and mvs not in seen_msp:
                            seen_msp.add(mvs)
                            extracted_mask_spans.append(mvs)
            extracted_mask_spans.sort(key=len, reverse=True)
        modifier_norm_keys = lex.attr_norm_keys(
            (
                "color",
                "dial_color",
                "hardware_color",
                "material",
                "case_material",
                "bezel_material",
                "strap_material",
                "crystal_material",
                "metal",
                "gemstone",
            )
        )
        modifier_single_chars = frozenset(k for k in modifier_norm_keys if len(k) == 1)

    # Collect all valid non-overlapping rule hits across scan fields
    valid_hits: list[tuple[int, int, CompiledApprovedRule, str, str, list[int]]] = []
    # Tuple: (bucket_priority, -norm_len, rule, field, verbatim, [s, e])

    for b_prio, b_key in enumerate(buckets):
        fc_idx = m2_release.rules_first_char_index.get(b_key)
        if not fc_idx:
            continue
        for fk in scan_fields:
            raw_ft = field_texts.get(fk, "")
            if not raw_ft:
                continue
            is_desc_field = fk in text_ctx_fields or fk in ("title", "name", "sku_name")
            if (
                code == "series"
                and not is_desc_field
                and r65_active
                and lex.is_r65_non_series(
                    raw_ft,
                    brand_concept_id=brand_rep_cid,
                    parse_cfg=pcfg,
                    compiled_parse=compiled_parse,
                    unknown_sentinels=compiled.unknown_sentinels,
                    fold_fn=fold_fn,
                )[0]
            ):
                # Never carve sub-tokens (e.g. 'V' from '双V') out of a structured series field rejected by R6.5
                continue
            scan_ft = (
                _mask_descriptive_text_preserving_len(
                    raw_ft, fb_cfg=fb_cfg, compiled_mask=mask_c, extracted_spans=extracted_mask_spans
                )
                if (code == "series" and is_desc_field and (fb_cfg or mask_c is not None or extracted_mask_spans))
                else raw_ft
            )
            norm_ft = lex.normalize(scan_ft, attr_code=code)
            if not norm_ft:
                continue

            # Candidate filtering via first-char index
            cands: list[tuple[int, CompiledApprovedRule]] = []
            seen_ranks: set[int] = set()
            for ch in set(norm_ft):
                b_items = fc_idx.get(ch)
                if b_items:
                    for rank, rule in b_items:
                        if rank not in seen_ranks and rule.normalized_surface in norm_ft:
                            seen_ranks.add(rank)
                            cands.append((rank, rule))
            if not cands:
                continue
            cands.sort(key=lambda x: x[0])

            # Lazy span map + brand spans only when a rule candidate actually appears in this field
            norm_ft_sp, span_map = lex.normalize_with_spans(scan_ft, attr_code=code)
            brand_spans = _find_brand_spans_in_norm_text(norm_ft_sp, brand_surfs_norm)
            occupied: list[tuple[int, int]] = []

            for _rank, rule in cands:
                if not m2_release.rule_matches_context(rule, category=category, source_field=fk):
                    continue
                if r65_active and (
                    lex.is_r65_non_series(
                        rule.surface,
                        brand_concept_id=brand_rep_cid,
                        parse_cfg=pcfg,
                        compiled_parse=compiled_parse,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn,
                    )[0]
                    or lex.is_r65_non_series(
                        rule.target_canonical_name,
                        brand_concept_id=brand_rep_cid,
                        parse_cfg=pcfg,
                        compiled_parse=compiled_parse,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn,
                    )[0]
                ):
                    continue
                needle = rule.normalized_surface
                is_short_ascii = needle.isascii() and len(needle) <= 2
                pos = norm_ft_sp.find(needle)
                while pos >= 0:
                    end = pos + len(needle)
                    if (
                        _ascii_boundary_ok(norm_ft_sp, pos, end)
                        and not _overlaps_any_span((pos, end), brand_spans)
                        and not _overlaps_any_span((pos, end), occupied)
                    ):
                        # Recover exact original unfolded verbatim span from raw_ft
                        if end <= len(span_map):
                            o_start = span_map[pos][0]
                            o_end = span_map[end - 1][1]
                            verbatim = raw_ft[o_start:o_end]
                        else:
                            o_start, o_end = 0, len(raw_ft)
                            verbatim = rule.surface

                        # Strict boundary & longer-word guards for `series`
                        if code == "series":
                            if is_short_ascii and not _strict_short_ascii_boundary_ok(raw_ft, o_start, o_end):
                                pos = norm_ft_sp.find(needle, pos + 1)
                                continue
                            if is_desc_field and not needle.isascii() and _is_cjk_prefix_of_modifier_token(
                                raw_ft, o_start, o_end, lex, modifier_norm_keys, modifier_single_chars
                            ):
                                pos = norm_ft_sp.find(needle, pos + 1)
                                continue

                        if r65_active and lex.is_r65_non_series(
                            verbatim,
                            brand_concept_id=brand_rep_cid,
                            parse_cfg=pcfg,
                            compiled_parse=compiled_parse,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=fold_fn,
                        )[0]:
                            pos = norm_ft_sp.find(needle, pos + 1)
                            continue

                        # Check part / negation / gift / compatibility context guard
                        probe_slot = {
                            "code": code,
                            "status": "ok",
                            "value": rule.target_canonical_name,
                            "rawValue": verbatim,
                            "source": "text",
                            "sourceField": fk,
                            "span": verbatim,
                        }
                        ok_ctx, _ = _check_part_and_local_context(
                            code,
                            probe_slot,
                            attr,
                            dict(field_texts),
                            all_listing_text,
                            text_ctx_fields,
                            fold_fn=fold_fn,
                            compiled_parse=compiled_parse,
                            folded_all_listing=folded_all_listing,
                        )
                        if ok_ctx and visual_evidence is not None:
                            ok_ctx = not visual_evidence.excludes_span(fold_fn(fk), fold_fn(raw_ft), fold_fn(verbatim))
                        if ok_ctx:
                            # Check adjacent protected token guard on specific/composite attributes
                            window_start = max(0, o_start - 8)
                            window_end = min(len(raw_ft), o_end + 8)
                            enclosing_check = raw_ft[window_start:window_end] if gran in ("specific", "composite") else verbatim
                            ok_pf = _passes_protected_feature_guard(
                                attr_code=code,
                                granularity=gran,
                                raw_surface=verbatim if gran not in ("specific", "composite") else enclosing_check,
                                target_concept_id=rule.target_concept_id,
                                m2_release=m2_release,
                                extra_res=extra_pf_res,
                            )
                            if ok_pf:
                                occupied.append((pos, end))
                                valid_hits.append((b_prio, -len(needle), rule, fk, verbatim, [o_start, o_end]))
                                break
                    pos = norm_ft_sp.find(needle, pos + 1)

    if not valid_hits:
        return None

    # Conflict check: if distinct target concepts are matched in the same item at highest priority, abstain safely!
    valid_hits.sort(key=lambda x: (x[0], x[1], x[2].rule_id))
    top_prio = valid_hits[0][0]
    top_hits = [h for h in valid_hits if h[0] == top_prio]
    distinct_targets = {h[2].target_concept_id for h in top_hits}
    if len(distinct_targets) > 1:
        if rule_conflicts is not None:
            rule_conflicts[code] = sorted({h[2].rule_id for h in top_hits})
        return None

    _, _, best_rule, best_fk, best_verbatim, best_span_cp = top_hits[0]
    return best_rule, best_fk, best_verbatim, best_span_cp


def restore_m1_base_attributes(persisted_attrs: Mapping[str, Any]) -> dict[str, Any]:
    """Losslessly reverse M2 grouping mutations on persisted `pi_items.attributes_json` back to M1 base slots."""
    restored: dict[str, Any] = {}
    if not isinstance(persisted_attrs, Mapping):
        return restored
    for code, slot in persisted_attrs.items():
        if not isinstance(slot, Mapping):
            continue
        if "_m1OriginalSlot" in slot:
            orig = slot.get("_m1OriginalSlot")
            if isinstance(orig, Mapping):
                restored[str(code)] = deepcopy(dict(orig))
            # If orig is None, slot did not exist in M1 before M2 filled it -> omit
            continue
        if slot.get("m2RuleFilled"):
            # Legacy fallback when `_m1OriginalSlot` was not captured
            restored[str(code)] = {
                "code": str(code),
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "parsedValue": None,
                "source": "none",
                "sourceField": "",
                "span": "",
            }
            continue
        restored[str(code)] = deepcopy(dict(slot))
    return restored


def _slot_violates_r65(
    slot: Mapping[str, Any],
    *,
    lex: Any,
    brand_ids: tuple[str, ...],
    attr: dict[str, Any],
    compiled: CompiledV4Profile,
    compiled_parse: Any = None,
) -> tuple[bool, str]:
    """Return `(True, reason)` if any surface of a `series` slot hits R6.5 non-series rules."""
    if not getattr(lex, "has_r65", False):
        return False, ""
    from product_intel.v4_extractor import _fold_fn_for

    pcfg = attr.get("parseConfig") or {}
    fold_fn = _fold_fn_for(compiled)
    seen_cands: set[str] = set()
    for key in ("rawValue", "span", "value"):
        v = slot.get(key)
        if not isinstance(v, str):
            continue
        vs = v.strip()
        if not vs or vs in seen_cands:
            continue
        seen_cands.add(vs)
        hit, reason = lex.is_r65_non_series(
            vs,
            brand_concept_ids=brand_ids,
            parse_cfg=pcfg,
            compiled_parse=compiled_parse,
            unknown_sentinels=compiled.unknown_sentinels,
            fold_fn=fold_fn,
        )
        if hit:
            return True, reason or "r65_non_series"
    return False, ""


def _surface_violates_brand_only(
    *,
    attr_code: str,
    slot: Mapping[str, Any],
    rep_cid: str,
    rep_ent: Any,
    brand_rep_cid: str | None,
    brand_conflicted: bool,
    m2_release: CompiledM2Release,
) -> tuple[bool, str]:
    """Return `(violates, reason)` if an M1 matched surface is restricted by `brandOnlySurfaces`."""
    if not m2_release.brand_only_allowed_brands:
        return False, ""
    lex = m2_release.lexicon
    raw_v = str(slot.get("rawValue") or "").strip()
    span_v = str(slot.get("span") or "").strip()
    val_v = str(slot.get("value") or "").strip()

    norm_raw = lex.normalize(raw_v, attr_code=attr_code) if raw_v else ""
    norm_span = lex.normalize(span_v, attr_code=attr_code) if span_v else ""
    norm_val = lex.normalize(val_v, attr_code=attr_code) if val_v else ""

    matched_allowed_brands: frozenset[str] | None = None
    # 1. Exact check on rawValue / span first
    for cand_norm in (norm_raw, norm_span):
        if cand_norm and m2_release.is_surface_brand_only(attr_code, cand_norm):
            matched_allowed_brands = m2_release.brand_only_brands_for(attr_code, cand_norm)
            break

    # 2. Check concept's brand-only surfaces when canonical itself is brand-only or phrase only matched a brand-only surface
    if matched_allowed_brands is None:
        concept_bo_surfs = (
            m2_release.brand_only_surfaces_by_concept.get((attr_code, rep_cid), frozenset())
            if m2_release.brand_only_surfaces_by_concept
            else frozenset()
        )
        if concept_bo_surfs:
            # Determine if raw/span explicitly matched a non-brand-only official surface of this concept
            matched_official_non_bo = False
            probe_texts = [t for t in (norm_raw, norm_span) if t]
            if probe_texts:
                for sf in getattr(rep_ent, "surfaces", ()):
                    sf_norm = lex.normalize(sf, attr_code=attr_code)
                    if not sf_norm or sf_norm in concept_bo_surfs or m2_release.is_surface_brand_only(attr_code, sf_norm):
                        continue
                    if any(pt == sf_norm or (len(sf_norm) >= 2 and sf_norm in pt) for pt in probe_texts):
                        matched_official_non_bo = True
                        break
            if not matched_official_non_bo:
                if norm_val and norm_val in concept_bo_surfs:
                    matched_allowed_brands = m2_release.brand_only_brands_for(attr_code, norm_val)
                elif probe_texts:
                    for bo_sf in concept_bo_surfs:
                        if any(bo_sf in pt for pt in probe_texts):
                            matched_allowed_brands = m2_release.brand_only_brands_for(attr_code, bo_sf)
                            break

    if matched_allowed_brands is None:
        return False, ""
    if brand_conflicted:
        return True, "m2_brand_conflict_scope_invalidated"
    if not brand_rep_cid:
        return True, "m2_brand_only_surface_without_verified_brand"
    if matched_allowed_brands and brand_rep_cid not in matched_allowed_brands:
        return True, "m2_cross_brand_scope_invalidated"
    return False, ""


def iter_multi_atoms(slot):
    """Yield the same raw value and source in the delta scanner and the grouper."""
    if not isinstance(slot, Mapping) or slot.get("status") != "ok":
        return
    values = slot.get("value") or slot.get("values") or []
    for atom in values if isinstance(values, list) else [values]:
        data = atom if isinstance(atom, Mapping) else {}
        raw = data.get("value") or data.get("rawValue") if isinstance(atom, Mapping) else atom
        if raw is not None and str(raw).strip():
            yield str(raw).strip(), data.get("sourceField") or slot.get("sourceField") or ""


def project_v4_text(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    item_result: dict[str, Any],
    field_texts: Mapping[str, str],
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute M2 five-class groups, scoped nickname rules, and internal pending OOV groups on one V4 item result.

    Returns a new dict (does NOT mutate `item_result["attributes"]` in place for M1-valid slots)
    with updated `attributes`, `groups`, `canonicalBrand`, `m2ReleaseId`, `m2ReleaseDigest`,
    and `m2RuleFilledAttrs`.
    """
    status = str(item_result.get("status") or "ok").strip().lower()
    category = str(item_result.get("category") or "").strip()
    branch: CompiledBranch | None = compiled.branches_by_category.get(category)

    if status != "ok" or branch is None or branch.terminal:
        out = dict(item_result)
        out["groups"] = {}
        out["canonicalBrand"] = None
        out["m2ReleaseId"] = m2_release.release_id
        out["m2ReleaseDigest"] = m2_release.release_digest
        out["m2RuleFilledAttrs"] = []
        return out

    lex = m2_release.lexicon
    raw_attrs = item_result.get("attributes") or {}
    attrs_out: dict[str, dict[str, Any]] = {k: dict(v) for k, v in raw_attrs.items() if isinstance(v, dict)}
    oov_evidences: list[dict[str, Any]] = list(item_result.get("oovEvidences") or [])
    oov_by_attr: dict[str, list[dict[str, Any]]] = {}
    for ev in oov_evidences:
        if isinstance(ev, dict) and ev.get("attrCode"):
            oov_by_attr.setdefault(str(ev["attrCode"]), []).append(ev)

    contracts = (binding or {}).get("fieldContracts") or {}
    desc_fields = [str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f)]
    labeled_fields = [str(f) for f in (contracts.get("labeledTextFields") or []) if str(f)]
    text_ctx_fields = set(desc_fields) | set(labeled_fields)
    has_any_approved_rules = bool(m2_release.rules_by_key)
    disable_cpu_rules = bool((item_result.get("trace") or {}).get("disableCpuRules"))
    has_r65 = bool(getattr(lex, "has_r65", False))
    retired_cids = getattr(lex, "retired_concept_ids", frozenset()) or frozenset()
    has_retired = bool(retired_cids)
    _all_listing_cache: list[str] = []

    def _get_all_listing_text() -> str:
        if not _all_listing_cache:
            _all_listing_cache.append(" ".join(str(v) for v in field_texts.values() if v))
        return _all_listing_cache[0]

    compiled_ap = branch.compiled_attr_parse

    ordered_attrs = _topological_attr_order(branch.effective_attrs)
    groups_out: dict[str, Any] = {}
    resolved_parent_ids: dict[str, str] = {}
    m2_rule_filled_attrs: list[str] = []
    visual_rules = ({s.code: s.evidence for s in compiled.visual_contract.branches.get(category, ())}
                    if compiled.visual_contract else {})
    rule_conflicts: dict[str, list[str]] = {}

    # Track whether the release uses a different lexicon version/manifest than M1 (e.g. 3.0.8 vs 3.0.7)
    lexicon_changed = (
        compiled.lexicon is None or lex.manifest_sha256 != compiled.lexicon.manifest_sha256
    )

    # Helper to determine verified brand status (updated right after `brand` is processed!)
    brand_rep_cid: str | None = None
    raw_brand_slot = raw_attrs.get("brand")
    raw_brand_cid: str | None = (
        str(raw_brand_slot.get("conceptId") or "").strip() or None
        if isinstance(raw_brand_slot, Mapping) and str(raw_brand_slot.get("status") or "").strip().lower() == "ok"
        else None
    )
    brand_conflicted = False

    def _collect_scan_fields(attr: dict[str, Any]) -> list[str]:
        fields: list[str] = []
        seen: set[str] = set()
        extra_contract_fields: list[str] = []
        if attr["code"] in visual_rules:
            labels = visual_rules[attr["code"]].labels
            extra_contract_fields.extend([*labeled_fields, "text"])
            extra_contract_fields.extend(k for k in field_texts if normalize_alias_key(k.rsplit(".", 1)[-1]) in labels)
        if str(attr.get("code") or "") == "series":
            extra_contract_fields.extend(str(f) for f in (contracts.get("seriesFields") or []) if str(f))
        for f in (
            *(attr.get("sourceFieldHints") or []),
            *extra_contract_fields,
            *desc_fields,
            "title",
            "name",
            "sku_name",
            "series_name",
            "series_other_name",
            "alias_name",
            "sub_name",
        ):
            fs = str(f or "").strip()
            if fs and fs not in seen and fs in field_texts:
                seen.add(fs)
                fields.append(fs)
        return fields

    for attr in ordered_attrs:
        code = str(attr["code"])
        gran = _attr_granularity(attr)
        multi = bool(attr.get("multiValue"))
        cp = compiled_ap.get(code)
        scope_codes = [str(s).strip() for s in (attr.get("scopeAttrCodes") or []) if str(s).strip()]
        is_brand_scoped = "brand" in scope_codes
        is_open_attr = lex.is_open_value_attr(code) or gran in ("measure", "identifier")
        extra_pf_res = m2_release.protected_feature_res.get(code, ())

        slot = attrs_out.get(code)
        slot_status = str(slot.get("status") or "missing").strip().lower() if isinstance(slot, dict) else "missing"

        # Resolve semantic parent IDs from already-processed parent slots
        ordered_parents_list: list[tuple[str, str]] = []
        parents_complete = True
        for p_code in scope_codes:
            p_id = resolved_parent_ids.get(p_code)
            if p_id:
                ordered_parents_list.append((p_code, p_id))
            else:
                parents_complete = False
        ordered_parents = tuple(ordered_parents_list)

        # Check brand conflict explicitly
        if code == "brand" and slot_status == "unverifiable":
            brand_conflicted = True
            brand_rep_cid = None
            continue

        # ------------------------------------------------------------------
        # Case 1: Multi-value attribute (`multi_atomic`, e.g. `functions`)
        # ------------------------------------------------------------------
        if multi:
            atoms = list(iter_multi_atoms(slot))
            atom_values = [a for a, _ in atoms]
            active_entries: list[dict[str, Any] | None] = []
            seen_atom_keys: set[str] = set()
            kept_values: list[str] = []
            m2_filled_atoms: list[str] = []

            def _match_approved_rule_for_atom(raw, norm, field):
                scopes = [f"brand:{brand_rep_cid}"] if brand_rep_cid and not brand_conflicted else []
                if not is_brand_scoped:
                    scopes.append("")
                for scope in scopes:
                    rule = m2_release.lookup_approved_rule(code, scope, norm)
                    if not rule or not m2_release.rule_matches_context(rule, category=category, source_field=field):
                        continue
                    if not _passes_protected_feature_guard(
                        attr_code=code,
                        granularity=gran,
                        raw_surface=raw,
                        target_concept_id=rule.target_concept_id,
                        m2_release=m2_release,
                        extra_res=extra_pf_res,
                    ):
                        return False
                    if rule.target_concept_id in seen_atom_keys:
                        return True
                    seen_atom_keys.add(rule.target_concept_id)
                    kept_values.append(rule.target_canonical_name)
                    m2_filled_atoms.append(rule.target_canonical_name)
                    entry = _build_concept_group_entry(
                        attr_code=code,
                        granularity=gran,
                        ordered_parents=rule.target_ordered_parents,
                        rep_concept_id=rule.target_concept_id,
                        canonical_name=rule.target_canonical_name,
                        alias_scope_key=rule.alias_scope_key,
                        raw_alias=rule.surface,
                        normalized_alias=rule.normalized_surface,
                        rule_id=rule.rule_id,
                        rule_kind=rule.rule_kind,
                        alias_declared_in_release_id=m2_release.release_id,
                        atom_value=raw,
                    )
                    if m2_release.is_declared_group(code, entry["scopeKey"], entry["groupCode"]):
                        entry["declaredInReleaseId"] = m2_release.release_id
                    active_entries.append(entry)
                    return True
                return False

            for av, atom_field in atoms:
                if is_open_attr:
                    open_res = _canonicalize_measure_or_open(
                        attr=attr, raw_val=av, parsed_value=None, m2_release=m2_release, compiled_parse=cp
                    )
                    if open_res is not None:
                        payload, disp, akey = open_res
                        if akey in seen_atom_keys:
                            continue
                        seen_atom_keys.add(akey)
                        kept_values.append(av)
                        active_entries.append(
                            _build_open_group_entry(
                                attr_code=code,
                                ordered_parents=ordered_parents if parents_complete else (),
                                canonical_payload=payload,
                                canonical_name=disp,
                                normalized_alias=akey,
                                atom_value=av,
                            )
                        )
                    else:
                        kept_values.append(av)
                        active_entries.append(None)
                else:
                    hit = lex.lookup(code, av, category=category, brand_concept_id=brand_rep_cid)
                    if not hit.matched:
                        hit = lex.resolve_phrase(code, av, category=category, brand_concept_id=brand_rep_cid)
                    if hit.matched and hit.concept_id and hit.concept_id not in retired_cids:
                        rep_cid = m2_release.resolve_representative_concept_id(hit.concept_id)
                        if not rep_cid or rep_cid in retired_cids:
                            kept_values.append(av)
                            active_entries.append(None)
                            continue
                        rep_ent = m2_release.resolve_concept(rep_cid)
                        rep_label = rep_ent.canonical_label if rep_ent else (hit.canonical_label or av)
                        nk = lex.normalize(av, attr_code=code) or lex.normalize(rep_label, attr_code=code)
                        if rep_cid in seen_atom_keys:
                            continue
                        seen_atom_keys.add(rep_cid)
                        kept_values.append(av)
                        active_entries.append(
                            _build_concept_group_entry(
                                attr_code=code,
                                granularity=gran,
                                ordered_parents=ordered_parents if parents_complete else (),
                                rep_concept_id=rep_cid,
                                canonical_name=rep_label,
                                alias_scope_key=format_scope_key(ordered_parents) if parents_complete else "",
                                raw_alias=av,
                                normalized_alias=nk,
                                rule_kind="official",
                                atom_value=av,
                            )
                        )
                    else:
                        if _match_approved_rule_for_atom(av, lex.normalize(av, attr_code=code), atom_field):
                            continue
                        # Unmapped atom stays paired with explicit None slot (preserving alignment!)
                        kept_values.append(av)
                        active_entries.append(None)

            # Check OOV atoms for multi-value: approved rules fill new atoms, remaining valid OOV -> pending
            pending_entries: list[dict[str, Any]] = []
            seen_pending_keys: set[str] = set()
            scope_key_mv = format_scope_key(ordered_parents) if parents_complete else ""
            for ev in oov_by_attr.get(code, ()):
                norm_surf = normalize_oov_evidence_surface(ev, lexicon=lex, attr_code=code)
                raw_surf = str(ev.get("rawValue") or ev.get("span") or "").strip()
                src_f = str(ev.get("sourceField") or "").strip()
                if not norm_surf or not raw_surf or norm_surf in lex.placeholders:
                    continue
                if _match_approved_rule_for_atom(raw_surf, norm_surf, src_f):
                    continue
                # Rejected scoped atoms must not leak into the pending ledger.
                if (code, norm_surf) in m2_release.profile_rule_surfaces:
                    continue

                # Reviewer Directive #2: suppress pending alias if narrowed approved rule owns this key
                blocked_narrow = False
                if brand_rep_cid and m2_release.is_narrowed_blocked_surface(
                    code, f"brand:{brand_rep_cid}", norm_surf, category=category, source_field=src_f
                ):
                    blocked_narrow = True
                if not blocked_narrow and not is_brand_scoped and m2_release.is_narrowed_blocked_surface(
                    code, "", norm_surf, category=category, source_field=src_f
                ):
                    blocked_narrow = True
                if (
                    blocked_narrow
                    or (is_brand_scoped and not parents_complete)
                    or m2_release.lookup_approved_rule(code, scope_key_mv, norm_surf) is not None
                ):
                    continue
                if norm_surf not in seen_pending_keys and not is_open_attr:
                    seen_pending_keys.add(norm_surf)
                    pending_entries.append(
                        _build_pending_oov_group_entry(
                            attr_code=code,
                            ordered_parents=ordered_parents if parents_complete else (),
                            raw_value=raw_surf,
                            normalized_surface=norm_surf,
                            atom_value=raw_surf,
                        )
                    )

            if m2_filled_atoms:
                orig_mv_slot = deepcopy(raw_attrs.get(code)) if isinstance(raw_attrs.get(code), Mapping) else None
                if code not in attrs_out or attrs_out[code].get("status") != "ok":
                    first_ev = oov_by_attr.get(code, [{}])[0]
                    attrs_out[code] = {
                        "code": code,
                        "status": "ok",
                        "rawValue": (orig_mv_slot or {}).get("rawValue", [e.get("rawValue") for e in oov_by_attr.get(code, ())]),
                        "value": kept_values,
                        "values": kept_values,
                        "parsedValue": kept_values,
                        "source": first_ev.get("source") or "text",
                        "sourceField": first_ev.get("sourceField") or "",
                        "span": first_ev.get("span") or "",
                        "multiValue": True,
                        "m2RuleFilled": True,
                        "m2RuleFilledAtoms": m2_filled_atoms,
                        "m2Source": "approved_rule",
                        "_m1OriginalSlot": orig_mv_slot,
                    }
                else:
                    attrs_out[code]["value"] = kept_values
                    attrs_out[code]["values"] = kept_values
                    attrs_out[code]["m2RuleFilledAtoms"] = m2_filled_atoms
                    attrs_out[code]["_m1OriginalSlot"] = orig_mv_slot
                m2_rule_filled_attrs.append(code)
            elif slot_status == "ok" and isinstance(slot, dict) and kept_values != atom_values:
                attrs_out[code]["value"] = kept_values
                attrs_out[code]["values"] = kept_values

            if pending_entries:
                groups_out[code] = {"items": active_entries, "pending": pending_entries}
            elif active_entries:
                groups_out[code] = active_entries
            continue

        # ------------------------------------------------------------------
        # Case 2: Scalar slot already `ok` in M1 (preserve 3.0.7 attribute value!)
        # ------------------------------------------------------------------
        invalidated_orig_slot: dict[str, Any] | None = None
        invalidated_by_r65_or_retired = False
        series_brand_ids: tuple[str, ...] = ()
        if code == "series" and not brand_conflicted:
            series_brand_ids = tuple(
                dict.fromkeys(b for b in (brand_rep_cid, raw_brand_cid if brand_rep_cid else None) if b)
            )

        def _invalidate_slot(reason_str: str) -> None:
            nonlocal invalidated_orig_slot
            if isinstance(slot, dict):
                invalidated_orig_slot = deepcopy(slot)
            attrs_out[code] = {
                "code": code,
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "parsedValue": None,
                "source": "none",
                "sourceField": "",
                "span": "",
                "abstainReason": reason_str,
                "_m1OriginalSlot": invalidated_orig_slot,
            }

        if slot_status == "ok" and isinstance(slot, dict):
            val_str = str(slot.get("value") or "").strip()
            if not val_str:
                continue

            if is_open_attr:
                open_res = _canonicalize_measure_or_open(
                    attr=attr,
                    raw_val=val_str,
                    parsed_value=slot.get("parsedValue"),
                    m2_release=m2_release,
                    compiled_parse=cp,
                )
                if open_res is not None:
                    payload, disp, akey = open_res
                    if not is_brand_scoped or parents_complete:
                        g_ent = _build_open_group_entry(
                            attr_code=code,
                            ordered_parents=ordered_parents if parents_complete else (),
                            canonical_payload=payload,
                            canonical_name=disp,
                            normalized_alias=akey,
                        )
                        groups_out[code] = g_ent
                        resolved_parent_ids[code] = g_ent["groupCode"]
                continue

            # R6.5 non-series check (pure CPU, lexicon-driven, no-op when release lexicon lacks R6.5)
            if code == "series" and has_r65:
                r65_hit, r65_reason = _slot_violates_r65(
                    slot,
                    lex=lex,
                    brand_ids=series_brand_ids,
                    attr=attr,
                    compiled=compiled,
                    compiled_parse=cp,
                )
                if r65_hit:
                    _invalidate_slot(r65_reason)
                    invalidated_by_r65_or_retired = True
                    slot_status = "missing"

            if slot_status == "ok":
                # Closed concept-backed scalar slot:
                # Reviewer #1: NEVER overwrite M1's 3.0.7 `attributes[code]["value"]`,
                # ONLY map to representative concept ID when computing `groups[code]`!
                m1_cid = str(slot.get("conceptId") or "").strip() or None
                if m1_cid is None:
                    lk = lex.lookup(code, val_str, category=category, brand_concept_id=brand_rep_cid)
                    if not lk.matched:
                        lk = lex.resolve_phrase(code, val_str, category=category, brand_concept_id=brand_rep_cid)
                    if lk.matched and lk.concept_id:
                        m1_cid = lk.concept_id

                if m1_cid is None:
                    continue

                # 3.0.9 retired concept check: retired IDs are treated as non-existent!
                if has_retired and m1_cid in retired_cids:
                    _invalidate_slot("m2_retired_concept_invalidated")
                    invalidated_by_r65_or_retired = True
                    slot_status = "missing"
                else:
                    rep_cid = m2_release.resolve_representative_concept_id(m1_cid)
                    if has_retired and rep_cid in retired_cids:
                        rep_cid = None
                    rep_ent = m2_release.resolve_concept(rep_cid) if rep_cid else None
                    if rep_cid is None or rep_ent is None or code not in rep_ent.attributes:
                        # Re-lookup in release lexicon by value if old concept was removed in 3.0.8/3.0.9
                        lk2 = lex.lookup(code, val_str, category=category, brand_concept_id=brand_rep_cid)
                        if lk2.matched and lk2.concept_id and lk2.concept_id not in retired_cids:
                            rep_cid = m2_release.resolve_representative_concept_id(lk2.concept_id)
                            rep_ent = m2_release.resolve_concept(rep_cid) if (rep_cid and rep_cid not in retired_cids) else None
                        else:
                            rep_cid = None
                            rep_ent = None
                    elif rep_cid in lex.concepts:
                        eff_mapped = _effective_group_representative(m2_release, code, rep_cid)
                        if eff_mapped is not None and eff_mapped[0] != rep_cid:
                            rep_cid = eff_mapped[0]
                            rep_ent = m2_release.resolve_concept(rep_cid)

                    if rep_cid is None or rep_ent is None:
                        if has_r65 or has_retired:
                            _invalidate_slot("m2_removed_concept_invalidated")
                            invalidated_by_r65_or_retired = True
                            slot_status = "missing"
                        else:
                            continue

            if slot_status == "ok" and code == "series" and (has_r65 or has_retired) and lexicon_changed and compiled.lexicon is not None:
                # Detect aliases/pattern synonyms removed from formal series in 3.0.9 (e.g. M1 replayed 3.0.7)
                removed_syn = False
                old_brand_for_lk = raw_brand_cid or brand_rep_cid
                for probe_k in ("rawValue", "span"):
                    pv = str(slot.get(probe_k) or "").strip()
                    if not pv or pv == val_str:
                        continue
                    old_lk = compiled.lexicon.lookup("series", pv, category=category, brand_concept_id=old_brand_for_lk)
                    if not (old_lk.matched and old_lk.concept_id == m1_cid):
                        continue
                    new_lk = lex.lookup("series", pv, category=category, brand_concept_id=brand_rep_cid)
                    new_rep = m2_release.resolve_representative_concept_id(new_lk.concept_id) if (new_lk.matched and new_lk.concept_id) else None
                    if new_rep == rep_cid:
                        continue
                    new_rp = lex.resolve_phrase("series", pv, category=category, brand_concept_id=brand_rep_cid)
                    new_rp_rep = m2_release.resolve_representative_concept_id(new_rp.concept_id) if (new_rp.matched and new_rp.concept_id) else None
                    if new_rp_rep == rep_cid:
                        continue
                    # Also check if moved to an approved rule targeting the same rep_cid
                    pv_norm = lex.normalize(pv, attr_code="series")
                    if brand_rep_cid and pv_norm:
                        appr_r = m2_release.lookup_approved_rule("series", f"brand:{brand_rep_cid}", pv_norm)
                        if appr_r is not None and appr_r.target_concept_id == rep_cid:
                            continue
                    removed_syn = True
                    break
                if removed_syn:
                    _invalidate_slot("m2_removed_synonym_invalidated")
                    invalidated_by_r65_or_retired = True
                    slot_status = "missing"

            if slot_status == "ok":
                assert rep_cid is not None and rep_ent is not None
                # Re-verify brand scope & per-surface brand_only restrictions under release snapshot
                target_brands = tuple(
                    m2_release.resolve_representative_concept_id(b) or b for b in rep_ent.brand_scopes
                )
                bo_violates, bo_reason = _surface_violates_brand_only(
                    attr_code=code,
                    slot=slot,
                    rep_cid=rep_cid,
                    rep_ent=rep_ent,
                    brand_rep_cid=brand_rep_cid,
                    brand_conflicted=brand_conflicted,
                    m2_release=m2_release,
                )

                if bo_violates:
                    _invalidate_slot(bo_reason)
                    if not brand_rep_cid or brand_conflicted:
                        continue
                    # Verified brand present: fall through to Case 4 so this brand's own rule/lexicon can resolve!
                    slot_status = "missing"
                else:
                    eff_parents = ordered_parents
                    scope_failed = False
                    if target_brands:
                        if brand_conflicted:
                            if lexicon_changed or m2_release.brand_only_allowed_brands:
                                _invalidate_slot("m2_brand_conflict_scope_invalidated")
                            continue
                        if brand_rep_cid:
                            if brand_rep_cid not in target_brands:
                                if lexicon_changed or m2_release.brand_only_allowed_brands or has_any_approved_rules:
                                    _invalidate_slot("m2_cross_brand_scope_invalidated")
                                    scope_failed = True
                                else:
                                    continue
                            else:
                                eff_parents = (("brand", brand_rep_cid),)
                        else:
                            if rep_ent.requires_brand_scope or not rep_ent.export_global_key or len(target_brands) != 1:
                                if lexicon_changed or m2_release.brand_only_allowed_brands:
                                    _invalidate_slot("m2_missing_brand_scope_invalidated")
                                continue
                            eff_parents = (("brand", target_brands[0]),)
                    elif is_brand_scoped:
                        if not parents_complete:
                            continue
                        eff_parents = ordered_parents
                    else:
                        eff_parents = ()

                    if scope_failed:
                        # Cross-brand M1 leak invalidated under verified brand -> fall through to Case 4!
                        slot_status = "missing"
                    else:
                        raw_surf_clean = val_str
                        norm_surf = lex.normalize(val_str, attr_code=code) or lex.normalize(rep_ent.canonical_label, attr_code=code)
                        raw_v_orig = slot.get("rawValue")
                        if isinstance(raw_v_orig, str) and raw_v_orig.strip() and raw_v_orig.strip() != val_str:
                            raw_v_clean = nfkc_clean(raw_v_orig)
                            if raw_v_clean and raw_v_clean != val_str:
                                raw_lk = lex.lookup(code, raw_v_clean, category=category, brand_concept_id=brand_rep_cid)
                                if raw_lk.matched and raw_lk.concept_id:
                                    raw_lk_rep = m2_release.resolve_representative_concept_id(raw_lk.concept_id)
                                    if raw_lk_rep == rep_cid and raw_lk.normalized_key:
                                        raw_surf_clean = raw_v_clean
                                        norm_surf = raw_lk.normalized_key
                        g_ent = _official_scalar_group(
                            m2_release, code, gran, eff_parents, rep_ent, raw_surf_clean, norm_surf,
                        )
                        groups_out[code] = g_ent
                        resolved_parent_ids[code] = rep_cid
                        if code == "brand":
                            brand_rep_cid = rep_cid
                        continue

        # ------------------------------------------------------------------
        # Case 3: Scalar slot is `unverifiable` -> never fill via nickname!
        #         Exception under 3.0.9: if conflict was caused by an R6.5 non-series
        #         or retired concept (e.g. structured logo mark vs title formal series),
        #         resolve STRICTLY from M1's existing `conflictingValues` candidates
        #         (no new substring scan across fields!).
        # ------------------------------------------------------------------
        if slot_status == "unverifiable":
            if code == "series" and (has_r65 or has_retired) and isinstance(slot, dict):
                cvals = slot.get("conflictingValues")
                if isinstance(cvals, list) and cvals:
                    from product_intel.v4_extractor import _fold_fn_for

                    pcfg_u = attr.get("parseConfig") or {}
                    fold_fn_u = _fold_fn_for(compiled)
                    had_invalid_cand = False
                    surviving_resolved: dict[str, tuple[Any, str, CompiledApprovedRule | None]] = {}
                    surviving_unresolved: set[str] = set()
                    can_brand_u = bool(brand_rep_cid) and not brand_conflicted

                    for cv in cvals:
                        cvs = str(cv or "").strip()
                        if not cvs:
                            continue
                        if has_r65 and lex.is_r65_non_series(
                            cvs,
                            brand_concept_ids=series_brand_ids,
                            parse_cfg=pcfg_u,
                            compiled_parse=cp,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=fold_fn_u,
                        )[0]:
                            had_invalid_cand = True
                            continue

                        lk_new = lex.lookup("series", cvs, category=category, brand_concept_id=brand_rep_cid)
                        if not lk_new.matched:
                            lk_new = lex.resolve_phrase("series", cvs, category=category, brand_concept_id=brand_rep_cid)
                        if lk_new.matched and lk_new.concept_id and lk_new.concept_id not in retired_cids:
                            rep_c = m2_release.resolve_representative_concept_id(lk_new.concept_id) or lk_new.concept_id
                            rep_e = m2_release.resolve_concept(rep_c) if (rep_c and rep_c not in retired_cids) else None
                            if rep_c and rep_e and "series" in rep_e.attributes:
                                t_brands = tuple(
                                    m2_release.resolve_representative_concept_id(b) or b for b in rep_e.brand_scopes
                                )
                                probe_c = {"rawValue": cvs, "span": cvs, "value": rep_e.canonical_label}
                                bo_c, _ = _surface_violates_brand_only(
                                    attr_code="series",
                                    slot=probe_c,
                                    rep_cid=rep_c,
                                    rep_ent=rep_e,
                                    brand_rep_cid=brand_rep_cid,
                                    brand_conflicted=brand_conflicted,
                                    m2_release=m2_release,
                                )
                                brand_ok_c = (
                                    (not t_brands)
                                    or (can_brand_u and brand_rep_cid in t_brands)
                                    or (not brand_rep_cid and not brand_conflicted and not rep_e.requires_brand_scope and rep_e.export_global_key and len(t_brands) == 1)
                                )
                                if not bo_c and brand_ok_c:
                                    surviving_resolved.setdefault(rep_c, (rep_e, cvs, None))
                                    continue

                        # Check if candidate mapped to a retired concept or removed alias in M1's old lexicon
                        was_old_retired_or_removed = False
                        if compiled.lexicon is not None:
                            lk_old = compiled.lexicon.lookup(
                                "series", cvs, category=category, brand_concept_id=raw_brand_cid or brand_rep_cid
                            )
                            if lk_old.matched and lk_old.concept_id:
                                if lk_old.concept_id in retired_cids:
                                    was_old_retired_or_removed = True
                                elif lexicon_changed:
                                    # Alias existed in old lexicon (e.g. removed pattern alias) but no longer resolves
                                    was_old_retired_or_removed = True
                        if was_old_retired_or_removed:
                            had_invalid_cand = True
                            continue

                        # Check if surviving existing candidate matches an M2 approved rule under verified brand
                        cv_norm = lex.normalize(cvs, attr_code="series")
                        if can_brand_u and brand_rep_cid and cv_norm:
                            r_cv = m2_release.lookup_approved_rule("series", f"brand:{brand_rep_cid}", cv_norm)
                            if r_cv is not None and m2_release.rule_matches_context(r_cv, category=category, source_field=str(slot.get("sourceField") or "")):
                                r_ent = m2_release.resolve_concept(r_cv.target_concept_id)
                                if r_ent is not None and r_cv.target_concept_id not in retired_cids:
                                    surviving_resolved.setdefault(r_cv.target_concept_id, (r_ent, cvs, r_cv))
                                    continue

                        surviving_unresolved.add(cv_norm or cvs)

                    if had_invalid_cand:
                        if not surviving_unresolved and len(surviving_resolved) == 1:
                            surv_cid, (surv_ent, surv_cv, surv_rule) = next(iter(surviving_resolved.items()))
                            orig_conflict_slot = deepcopy(slot)
                            surv_brands = tuple(
                                m2_release.resolve_representative_concept_id(b) or b for b in surv_ent.brand_scopes
                            )
                            if brand_rep_cid and (not surv_brands or brand_rep_cid in surv_brands):
                                surv_parents: tuple[tuple[str, str], ...] = (("brand", brand_rep_cid),)
                            elif len(surv_brands) == 1:
                                surv_parents = (("brand", surv_brands[0]),)
                            else:
                                surv_parents = ordered_parents if parents_complete else ()
                            surv_scope = format_scope_key(surv_parents)
                            surv_fk = str(slot.get("sourceField") or "")
                            surv_src = "structured" if surv_fk in ("series_name", "series_other_name", "alias_name", "sub_name") else "text"
                            surv_norm = (
                                surv_rule.normalized_surface
                                if surv_rule is not None
                                else (lex.normalize(surv_cv, attr_code="series") or lex.normalize(surv_ent.canonical_label, attr_code="series"))
                            )
                            attrs_out[code] = {
                                "code": code,
                                "status": "ok",
                                "rawValue": surv_cv,
                                "value": surv_ent.canonical_label,
                                "values": [surv_ent.canonical_label],
                                "conceptId": surv_cid,
                                "parsedValue": surv_ent.canonical_label,
                                "source": surv_src,
                                "sourceField": surv_fk,
                                "span": surv_cv,
                                "m2RuleFilled": True,
                                "m2Source": "r65_conflict_resolved",
                                "_m1OriginalSlot": orig_conflict_slot,
                            }
                            if surv_rule is not None:
                                attrs_out[code]["m2RuleId"] = surv_rule.rule_id
                                attrs_out[code]["m2RuleKind"] = surv_rule.rule_kind
                            m2_rule_filled_attrs.append(code)
                            g_ent = _build_concept_group_entry(
                                attr_code=code,
                                granularity=gran,
                                ordered_parents=surv_rule.target_ordered_parents if surv_rule is not None else surv_parents,
                                rep_concept_id=surv_cid,
                                canonical_name=surv_ent.canonical_label,
                                alias_scope_key=surv_rule.alias_scope_key if surv_rule is not None else surv_scope,
                                raw_alias=surv_rule.surface if surv_rule is not None else surv_cv,
                                normalized_alias=surv_norm,
                                rule_id=surv_rule.rule_id if surv_rule is not None else None,
                                rule_kind=surv_rule.rule_kind if surv_rule is not None else "official",
                                alias_declared_in_release_id=m2_release.release_id if surv_rule is not None else None,
                            )
                            if m2_release.is_declared_group(code, g_ent["scopeKey"], g_ent["groupCode"]):
                                g_ent["declaredInReleaseId"] = m2_release.release_id
                            groups_out[code] = g_ent
                            resolved_parent_ids[code] = surv_cid
                            continue
                        if not surviving_unresolved and len(surviving_resolved) == 0:
                            _invalidate_slot("r65_conflict_invalidated")
                            invalidated_by_r65_or_retired = True
                            continue
            continue

        # ------------------------------------------------------------------
        # Case 4: Scalar slot is `missing` -> try M2 approved rules (OOV first, then dual-slot scan),
        #         and if still missing with valid unambiguous OOV, attach internal pending group.
        # ------------------------------------------------------------------
        if is_open_attr:
            continue

        # Missing or conflicting brand -> nickname MUST NOT fall into brand-scoped attr (e.g. `series`)!
        can_apply_brand_scoped = bool(brand_rep_cid) and not brand_conflicted

        matched_rule: CompiledApprovedRule | None = None
        matched_field = ""
        matched_span = ""
        matched_raw = ""
        matched_source = "text"

        # 4a. Check captured OOV evidences for this attribute first
        attr_oovs = oov_by_attr.get(code, [])
        if code == "series" and has_r65 and attr_oovs:
            from product_intel.v4_extractor import _fold_fn_for

            pcfg_oov = attr.get("parseConfig") or {}
            fold_fn_oov = _fold_fn_for(compiled)
            attr_oovs = [
                ev
                for ev in attr_oovs
                if not (
                    lex.is_r65_non_series(
                        str(ev.get("rawValue") or ev.get("span") or "").strip(),
                        brand_concept_ids=series_brand_ids,
                        parse_cfg=pcfg_oov,
                        compiled_parse=cp,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn_oov,
                    )[0]
                    or lex.is_r65_non_series(
                        str(ev.get("normalizedSurface") or "").strip(),
                        brand_concept_ids=series_brand_ids,
                        parse_cfg=pcfg_oov,
                        compiled_parse=cp,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn_oov,
                    )[0]
                )
            ]
        if attr_oovs and (not is_brand_scoped or can_apply_brand_scoped):
            oov_rule_hits: list[tuple[int, CompiledApprovedRule, dict[str, Any]]] = []
            for ev in attr_oovs:
                ns = normalize_oov_evidence_surface(ev, lexicon=lex, attr_code=code)
                rs = str(ev.get("rawValue") or ev.get("span") or "").strip()
                sf = str(ev.get("sourceField") or "").strip()
                if not ns or not rs:
                    continue
                if can_apply_brand_scoped and brand_rep_cid:
                    r_b = m2_release.lookup_approved_rule(code, f"brand:{brand_rep_cid}", ns)
                    if r_b is not None and m2_release.rule_matches_context(r_b, category=category, source_field=sf):
                        if _passes_protected_feature_guard(
                            attr_code=code,
                            granularity=gran,
                            raw_surface=rs,
                            target_concept_id=r_b.target_concept_id,
                            m2_release=m2_release,
                            extra_res=extra_pf_res,
                        ):
                            oov_rule_hits.append((0, r_b, ev))
                            continue
                if not is_brand_scoped:
                    r_u = m2_release.lookup_approved_rule(code, "", ns)
                    if r_u is not None and m2_release.rule_matches_context(r_u, category=category, source_field=sf):
                        if _passes_protected_feature_guard(
                            attr_code=code,
                            granularity=gran,
                            raw_surface=rs,
                            target_concept_id=r_u.target_concept_id,
                            m2_release=m2_release,
                            extra_res=extra_pf_res,
                        ):
                            oov_rule_hits.append((1, r_u, ev))

            if oov_rule_hits:
                oov_rule_hits.sort(key=lambda x: (x[0], -len(x[1].normalized_surface), x[1].rule_id))
                top_p = oov_rule_hits[0][0]
                top_targets = {h[1].target_concept_id for h in oov_rule_hits if h[0] == top_p}
                if len(top_targets) > 1 and code in visual_rules:
                    rule_conflicts[code] = sorted({h[1].rule_id for h in oov_rule_hits if h[0] == top_p})
                    continue
                if len(top_targets) == 1:
                    _, matched_rule, win_ev = oov_rule_hits[0]
                    matched_field = str(win_ev.get("sourceField") or "")
                    matched_span = str(win_ev.get("span") or win_ev.get("rawValue") or matched_rule.surface)
                    matched_raw = str(win_ev.get("rawValue") or matched_span)
                    matched_source = str(win_ev.get("source") or "text")

        # 4b. Dual-slot / direct bound-field exact scan for approved rules (skipped in disable_cpu_rules mode)
        if has_any_approved_rules and not disable_cpu_rules and matched_rule is None and (not is_brand_scoped or can_apply_brand_scoped):
            scan_fields = _collect_scan_fields(attr)
            if scan_fields:
                scan_hit = _scan_approved_rules_in_fields(
                    attr=attr,
                    category=category,
                    brand_rep_cid=brand_rep_cid if can_apply_brand_scoped else None,
                    brand_is_scoped_attr=is_brand_scoped,
                    field_texts=field_texts,
                    scan_fields=scan_fields,
                    m2_release=m2_release,
                    compiled=compiled,
                    all_listing_text=_get_all_listing_text(),
                    text_ctx_fields=text_ctx_fields,
                    compiled_parse=cp,
                    extracted_attrs={**raw_attrs, **attrs_out},
                    visual_evidence=visual_rules.get(code),
                    rule_conflicts=rule_conflicts if code in visual_rules else None,
                )
                if scan_hit is not None:
                    matched_rule, matched_field, matched_span, _span_cp = scan_hit
                    matched_raw = matched_span
                    matched_source = "text"

        if matched_rule is not None:
            orig_scalar_slot = (
                invalidated_orig_slot
                if invalidated_orig_slot is not None
                else (deepcopy(raw_attrs.get(code)) if isinstance(raw_attrs.get(code), Mapping) else None)
            )
            eff_rule = _effective_group_representative(m2_release, code, matched_rule.target_concept_id)
            rule_rep_cid = eff_rule[0] if eff_rule is not None else matched_rule.target_concept_id
            rule_canon_name = (
                eff_rule[1]
                if (eff_rule is not None and eff_rule[0] != matched_rule.target_concept_id)
                else matched_rule.target_canonical_name
            )
            # Fill slot via M2 approved rule and mark explicitly for A2 regression breakdown! (Reviewer #1)
            attrs_out[code] = {
                "code": code,
                "status": "ok",
                "rawValue": matched_raw,
                "value": rule_canon_name,
                "values": [rule_canon_name],
                "conceptId": rule_rep_cid,
                "parsedValue": rule_canon_name,
                "source": matched_source,
                "sourceField": matched_field,
                "span": matched_span,
                "m2RuleFilled": True,
                "m2RuleId": matched_rule.rule_id,
                "m2RuleKind": matched_rule.rule_kind,
                "m2Source": "approved_rule",
                "_m1OriginalSlot": orig_scalar_slot,
            }
            m2_rule_filled_attrs.append(code)
            g_ent = _build_concept_group_entry(
                attr_code=code,
                granularity=gran,
                ordered_parents=matched_rule.target_ordered_parents,
                rep_concept_id=rule_rep_cid,
                canonical_name=rule_canon_name,
                alias_scope_key=matched_rule.alias_scope_key,
                raw_alias=matched_rule.surface,
                normalized_alias=matched_rule.normalized_surface,
                rule_id=matched_rule.rule_id,
                rule_kind=matched_rule.rule_kind,
                declared_in_release_id=None,
                alias_declared_in_release_id=m2_release.release_id,
            )
            if m2_release.is_declared_group(code, g_ent["scopeKey"], g_ent["groupCode"]):
                g_ent["declaredInReleaseId"] = m2_release.release_id
            groups_out[code] = g_ent
            resolved_parent_ids[code] = rule_rep_cid
            if code == "brand":
                brand_rep_cid = rule_rep_cid
            continue

        # 4b2. If an M1 cross-brand leak was invalidated under a verified brand, re-check release lexicon under that verified brand
        if invalidated_orig_slot is not None and not invalidated_by_r65_or_retired and can_apply_brand_scoped and brand_rep_cid:
            orig_raw_v = str(invalidated_orig_slot.get("rawValue") or invalidated_orig_slot.get("span") or "").strip()
            if orig_raw_v:
                re_lk = lex.lookup(code, orig_raw_v, category=category, brand_concept_id=brand_rep_cid)
                if re_lk.matched and re_lk.concept_id:
                    re_rep_cid = m2_release.resolve_representative_concept_id(re_lk.concept_id)
                    re_ent = m2_release.resolve_concept(re_rep_cid) if re_rep_cid else None
                    if re_rep_cid and re_ent and code in re_ent.attributes:
                        re_brands = tuple(
                            m2_release.resolve_representative_concept_id(b) or b for b in re_ent.brand_scopes
                        )
                        if not re_brands or brand_rep_cid in re_brands:
                            re_parents = (("brand", brand_rep_cid),) if (re_brands or is_brand_scoped) else ()
                            re_scope = format_scope_key(re_parents)
                            re_norm = re_lk.normalized_key or lex.normalize(orig_raw_v, attr_code=code)
                            attrs_out[code] = {
                                "code": code,
                                "status": "ok",
                                "rawValue": orig_raw_v,
                                "value": re_ent.canonical_label,
                                "values": [re_ent.canonical_label],
                                "conceptId": re_rep_cid,
                                "parsedValue": re_ent.canonical_label,
                                "source": str(invalidated_orig_slot.get("source") or "text"),
                                "sourceField": str(invalidated_orig_slot.get("sourceField") or ""),
                                "span": str(invalidated_orig_slot.get("span") or orig_raw_v),
                                "m2RuleFilled": True,
                                "m2Source": "lexicon_brand_rescope",
                                "_m1OriginalSlot": invalidated_orig_slot,
                            }
                            m2_rule_filled_attrs.append(code)
                            g_ent = _build_concept_group_entry(
                                attr_code=code,
                                granularity=gran,
                                ordered_parents=re_parents,
                                rep_concept_id=re_rep_cid,
                                canonical_name=re_ent.canonical_label,
                                alias_scope_key=re_scope,
                                raw_alias=orig_raw_v,
                                normalized_alias=re_norm,
                                rule_kind="official",
                            )
                            if m2_release.is_declared_group(code, g_ent["scopeKey"], g_ent["groupCode"]):
                                g_ent["declaredInReleaseId"] = m2_release.release_id
                            groups_out[code] = g_ent
                            resolved_parent_ids[code] = re_rep_cid
                            continue

        # 4c. Still missing -> evaluate unapproved OOV for internal pending group
        if attr_oovs and (not is_brand_scoped or (can_apply_brand_scoped and parents_complete)):
            # Only attach pending group when there is a single unambiguous normalized OOV surface
            eligible_oovs: list[tuple[dict[str, Any], str, str]] = []
            seen_ns: set[str] = set()
            scope_key_cur = format_scope_key(ordered_parents) if parents_complete else ""
            for ev in attr_oovs:
                ns = normalize_oov_evidence_surface(ev, lexicon=lex, attr_code=code)
                rs = str(ev.get("rawValue") or ev.get("span") or "").strip()
                sf = str(ev.get("sourceField") or "").strip()
                if not ns or not rs or ns in lex.placeholders:
                    continue
                if ev.get("revertedToStructured"):
                    continue
                if invalidated_by_r65_or_retired and invalidated_orig_slot is not None:
                    orig_norm_set = {
                        lex.normalize(str(invalidated_orig_slot.get(k) or ""), attr_code=code)
                        for k in ("rawValue", "span", "value")
                        if invalidated_orig_slot.get(k)
                    }
                    if ns in orig_norm_set:
                        continue
                # Reviewer Directive #2: if an approved rule narrows conditions on this exact alias key,
                # DO NOT create a pending alias/group (avoid unique key collision on pi_attr_aliases)!
                if m2_release.is_narrowed_blocked_surface(
                    code, scope_key_cur, ns, category=category, source_field=sf
                ):
                    continue
                if brand_rep_cid and scope_key_cur == "" and m2_release.is_narrowed_blocked_surface(
                    code, f"brand:{brand_rep_cid}", ns, category=category, source_field=sf
                ):
                    continue
                # Also suppress pending alias if another category already owns this exact (attr, scope, surface) in lexicon
                if lex.lookup(code, ns, category=None, brand_concept_id=brand_rep_cid if is_brand_scoped else None).matched:
                    continue
                if ns not in seen_ns:
                    seen_ns.add(ns)
                    eligible_oovs.append((ev, ns, rs))

            if len(eligible_oovs) == 1:
                _ev0, ns0, rs0 = eligible_oovs[0]
                # Ensure pending key isn't already taken by an active approved rule in the same scope
                if m2_release.lookup_approved_rule(code, scope_key_cur, ns0) is None:
                    groups_out[code] = _build_pending_oov_group_entry(
                        attr_code=code,
                        ordered_parents=ordered_parents if parents_complete else (),
                        raw_value=rs0,
                        normalized_surface=ns0,
                    )

    out = dict(item_result)
    out["attributes"] = attrs_out
    out["groups"] = groups_out
    if has_r65 and oov_evidences:
        from product_intel.v4_extractor import _fold_fn_for

        series_attr = next((a for a in branch.effective_attrs if str(a.get("code")) == "series"), None)
        if series_attr is not None:
            s_pcfg = series_attr.get("parseConfig") or {}
            s_cp = compiled_ap.get("series")
            s_fold = _fold_fn_for(compiled)
            final_b_ids = (
                tuple(dict.fromkeys(b for b in (brand_rep_cid, raw_brand_cid if brand_rep_cid else None) if b))
                if not brand_conflicted
                else ()
            )
            filtered_oovs: list[dict[str, Any]] = []
            for ev in oov_evidences:
                if isinstance(ev, dict) and str(ev.get("attrCode") or "") == "series":
                    rs = str(ev.get("rawValue") or ev.get("span") or "").strip()
                    ns = str(ev.get("normalizedSurface") or "").strip()
                    if (
                        rs
                        and lex.is_r65_non_series(
                            rs,
                            brand_concept_ids=final_b_ids,
                            parse_cfg=s_pcfg,
                            compiled_parse=s_cp,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=s_fold,
                        )[0]
                    ) or (
                        ns
                        and lex.is_r65_non_series(
                            ns,
                            brand_concept_ids=final_b_ids,
                            parse_cfg=s_pcfg,
                            compiled_parse=s_cp,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=s_fold,
                        )[0]
                    ):
                        continue
                filtered_oovs.append(ev)
            out["oovEvidences"] = filtered_oovs
    out["canonicalBrand"] = brand_rep_cid
    out["m2ReleaseId"] = m2_release.release_id
    out["m2ReleaseDigest"] = m2_release.release_digest
    out["m2RuleFilledAttrs"] = m2_rule_filled_attrs
    if rule_conflicts:
        out["m2RuleConflicts"] = rule_conflicts
    return out


def _visual_group(release, attr, value, concept_id, text, *, category=None):
    code = attr["code"]
    cat = category or text.get("category")
    lex = release.lexicon
    retired = getattr(lex, "retired_concept_ids", frozenset()) or frozenset()
    scoped = release.resolve_concept(concept_id)
    if (not scoped or concept_id in retired or scoped.concept_id in retired
            or code not in scoped.attributes
            or (cat and scoped.concept_id not in lex._cat_allowed_cids_for(code, cat))):
        return None
    brand = text["canonicalBrand"]
    brand_conflicted = text["attributes"].get("brand", {}).get("status") == "unverifiable"
    hit = lex.lookup(code, value, category=cat, brand_concept_id=None if brand_conflicted else brand)
    if not hit.matched or not hit.concept_id or hit.concept_id in retired:
        return None
    raw_hit_cid = hit.raw_concept_id or hit.concept_id
    if release.resolve_representative_concept_id(raw_hit_cid) != scoped.concept_id:
        return None
    eff = _effective_group_representative(release, code, hit.concept_id)
    if eff is None:
        return None
    representative = release.resolve_concept(eff[0])
    if representative is None:
        return None
    granularity = _attr_granularity(attr)
    if not _passes_protected_feature_guard(
        attr_code=code, granularity=granularity, raw_surface=value,
        target_concept_id=representative.concept_id, m2_release=release,
        extra_res=release.protected_feature_res.get(code, ()),
    ):
        return None
    checked_ents = (scoped, representative) if scoped.concept_id != representative.concept_id else (representative,)
    for ent in checked_ents:
        restricted, _ = _surface_violates_brand_only(
            attr_code=code, slot={"rawValue": value, "value": value},
            rep_cid=ent.concept_id, rep_ent=ent, brand_rep_cid=brand,
            brand_conflicted=brand_conflicted,
            m2_release=release,
        )
        if restricted:
            return None
    scope = tuple(attr.get("scopeAttrCodes") or ())
    for ent in checked_ents:
        if ent.brand_scopes:
            if brand_conflicted or brand not in {release.resolve_representative_concept_id(b) for b in ent.brand_scopes}:
                return None
            scope = ("brand",)
    parents = []
    for parent in scope:
        group = text["groups"].get(parent)
        if not isinstance(group, dict) or group.get("isPendingOov"):
            return None
        parents.append((parent, group.get("targetConceptId") or group["groupCode"]))
    return _official_scalar_group(
        release, code, granularity, tuple(parents), representative,
        value, hit.normalized_key or lex.normalize(value, attr_code=code),
    )


def project_visual_evidence(compiled, release, raw, text):
    """Overlay accepted observations on a complete text projection. Never mutate either input."""
    plan = (raw.get("trace") or {}).get("visual")
    contract = compiled.visual_contract
    if not contract or not plan or raw["status"] != "ok":
        return text
    validate_visual_release(contract, release)
    if plan["contractDigest"] != contract.digest or plan["version"] != contract.version:
        raise ValueError("Visual evidence contract mismatch")
    if not plan["slots"]:
        return text
    category = raw["category"]
    branch = compiled.branches_by_category[category]
    attrs = dict(text["attributes"])
    groups = dict(text["groups"])
    decisions = {code: dict(data) for code, data in plan["slots"].items()}
    for slot in contract.branches[category]:
        code = slot.code
        decision = decisions[code]
        if not decision.get("accepted"):
            current = check_visual_admission(slot, decision["evidence"], raw, text)
            reason = decision.get("visualReason", "unobserved") if current["eligible"] else current["reason"]
            decision.update(applied=False, projectionReason=reason)
            continue
        if plan["stage"] != "completed":
            raise ValueError("Inconsistent visual evidence")
        checked = decide_visual_slot(
            slot, plan["subject"], decision["answer"], plan["image"]["processedSize"],
            compiled.pixel_params["minTargetBoxShortEdgePx"],
        )
        if (not decision["eligible"] or code not in plan["eligibleCodes"]
                or any(decision[key] != value for key, value in checked.items())):
            raise ValueError("Inconsistent visual evidence")
        value = checked["candidate"]
        cid = checked["conceptId"]
        current = check_visual_admission(slot, decision["evidence"], raw, text)
        if not current["eligible"]:
            decision.update(applied=False, projectionReason=current["reason"])
            continue
        group = _visual_group(release, branch.effective_attrs_by_code[code], value, cid, text, category=category)
        if group is None:
            decision.update(applied=False, projectionReason="scope_or_protection")
            continue
        attrs[code] = dict(
            code=code, status="ok", source="image", sourceField="", span="", rawValue=value,
            value=value, values=[value], conceptId=cid,
            parsedValue={"evidenceRef": f"trace.visual.slots.{code}"},
            _m1OriginalSlot=raw["attributes"][code],
        )
        groups[code] = group
        decision.update(applied=True, projectionReason="image")
    trace = dict(text["trace"], visual=dict(plan, slots=decisions))
    return dict(text, attributes=attrs, groups=groups, trace=trace)


def apply_v4_m2_grouping(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    item_result: dict[str, Any],
    field_texts: Mapping[str, str],
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = project_v4_text(
        compiled=compiled, m2_release=m2_release, item_result=item_result,
        field_texts=field_texts, binding=binding,
    )
    return project_visual_evidence(compiled, m2_release, item_result, text)
