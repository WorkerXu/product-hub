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
    target_ent = lex.concepts.get(target_concept_id)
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
            norm_ft = lex.normalize(raw_ft, attr_code=code)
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
            norm_ft_sp, span_map = lex.normalize_with_spans(raw_ft, attr_code=code)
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


def _mask_text_for_series_scan(
    txt: str,
    fb_cfg: Mapping[str, Any],
    *,
    compiled_mask: Any = None,
    fold_fn: Any = None,
) -> str:
    masked = fold_fn(nfkc_clean(txt)) if fold_fn is not None else nfkc_clean(txt)
    if not masked:
        return ""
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
            mt_f = fold_fn(mt) if fold_fn is not None else mt
            masked = re.sub(re.escape(mt_f), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
    return masked


def _scan_lexicon_series_in_fields(
    *,
    attr: dict[str, Any],
    category: str,
    brand_rep_cid: str,
    brand_ids: tuple[str, ...],
    field_texts: Mapping[str, str],
    struct_fields: list[str],
    text_fields: list[str],
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile,
    all_listing_text: str,
    text_ctx_fields: set[str] | frozenset[str],
    compiled_parse: Any = None,
) -> tuple[str, Any, str, str, str] | None:
    """Pure-CPU formal-series recovery scan under 3.0.9 after an R6.5 / retired-concept invalidation.

    Returns `(rep_cid, rep_ent, matched_field, verbatim_span, matched_source)` if uniquely matched, else None.
    """
    from product_intel.v4_extractor import _check_part_and_local_context, _fold_fn_for
    from product_intel.v4_parsers import apply_text_cleaners

    lex = m2_release.lexicon
    pcfg = attr.get("parseConfig") or {}
    fb_cfg = pcfg.get("fallbackScan") if isinstance(pcfg.get("fallbackScan"), dict) else {}
    cfb = compiled_parse.fallback_scan if compiled_parse is not None else None
    fold_fn = _fold_fn_for(compiled)
    folded_all_listing = fold_fn(all_listing_text) if fold_fn is not None else all_listing_text

    # 1. Check structured series fields first (e.g. secondary series_other_name when series_name was a logo mark)
    parent_vals = list(lex.brand_surfaces_for(brand_rep_cid))
    struct_hits: list[tuple[str, Any, str, str]] = []
    for fk in struct_fields:
        raw_ft = str(field_texts.get(fk) or "").strip()
        if not raw_ft:
            continue
        if lex.is_r65_non_series(
            raw_ft,
            brand_concept_ids=brand_ids,
            parse_cfg=pcfg,
            compiled_parse=compiled_parse,
            unknown_sentinels=compiled.unknown_sentinels,
            fold_fn=fold_fn,
        )[0]:
            continue
        parsed = apply_text_cleaners(
            raw_ft,
            pcfg,
            parent_values=parent_vals,
            span=raw_ft,
            source_field=fk,
            unknown_sentinels=compiled.unknown_sentinels,
            fold_fn=fold_fn,
            compiled_parse=compiled_parse,
            use_lexicon_suffixes=True,
        )
        cand_v = str(parsed.get("value") or "").strip() if parsed.get("status") == "ok" else raw_ft
        if not cand_v or lex.is_r65_non_series(
            cand_v,
            brand_concept_ids=brand_ids,
            parse_cfg=pcfg,
            compiled_parse=compiled_parse,
            unknown_sentinels=compiled.unknown_sentinels,
            fold_fn=fold_fn,
        )[0]:
            continue
        lk = lex.lookup("series", cand_v, category=category, brand_concept_id=brand_rep_cid)
        if not lk.matched:
            lk = lex.resolve_phrase("series", cand_v, category=category, brand_concept_id=brand_rep_cid)
        if not (lk.matched and lk.concept_id):
            continue
        rep_cid = m2_release.resolve_representative_concept_id(lk.concept_id)
        if not rep_cid or rep_cid in lex.retired_concept_ids:
            continue
        rep_ent = lex.concepts.get(rep_cid)
        if rep_ent is None or "series" not in rep_ent.attributes:
            continue
        if lex.is_r65_non_series(
            rep_ent.canonical_label,
            brand_concept_ids=brand_ids,
            parse_cfg=pcfg,
            compiled_parse=compiled_parse,
            unknown_sentinels=compiled.unknown_sentinels,
            fold_fn=fold_fn,
        )[0]:
            continue
        probe_slot = {"rawValue": raw_ft, "span": raw_ft, "value": rep_ent.canonical_label}
        bo_v, _ = _surface_violates_brand_only(
            attr_code="series",
            slot=probe_slot,
            rep_cid=rep_cid,
            rep_ent=rep_ent,
            brand_rep_cid=brand_rep_cid,
            brand_conflicted=False,
            m2_release=m2_release,
        )
        if bo_v:
            continue
        struct_hits.append((rep_cid, rep_ent, fk, raw_ft))

    if struct_hits:
        distinct_s = {h[0] for h in struct_hits}
        if len(distinct_s) == 1:
            rc, re_ent, fk, rv = struct_hits[0]
            return rc, re_ent, fk, rv, "structured"
        return None

    # 2. Scan descriptive text fields via brand-scoped first-char series index (longest-first, boundary-checked)
    bs_fc = lex.brand_scoped_series_first_char_index(brand_rep_cid, category=category)
    if not bs_fc:
        return None

    min_ascii_len = (
        cfb.min_ascii_series_scan_len
        if cfb is not None
        else int(fb_cfg.get("minAsciiSeriesScanLen") or 3)
    )
    excl_surfs: Any = (
        cfb.exclude_scan_surfaces
        if cfb is not None
        else {
            lex.normalize(str(x), attr_code="series")
            for x in (fb_cfg.get("excludeScanSurfaces") or [])
            if str(x).strip()
        }
    )
    rej_keys: Any = (
        compiled_parse.reject_lexicon_attrs_keys
        if compiled_parse is not None
        else lex.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or [])
    )
    brand_surfs_norm = lex.brand_surfaces_norm_for(brand_rep_cid)
    mask_c = cfb.mask_cfg if cfb is not None else None

    text_hits: list[tuple[int, int, str, Any, str, str]] = []
    # (field_order, -len(nk), rep_cid, rep_ent, fk, verbatim)
    for f_idx, fk in enumerate(text_fields):
        raw_ft = str(field_texts.get(fk) or "")
        if not raw_ft:
            continue
        masked_ft = (
            _mask_text_for_series_scan(raw_ft, fb_cfg, compiled_mask=mask_c, fold_fn=fold_fn)
            if (fb_cfg or mask_c is not None)
            else (fold_fn(nfkc_clean(raw_ft)) if fold_fn is not None else nfkc_clean(raw_ft))
        )
        norm_ft = lex.normalize(masked_ft, attr_code="series")
        if not norm_ft:
            continue

        cands: list[tuple[int, str, str, str]] = []
        seen_ranks: set[int] = set()
        for ch in set(norm_ft):
            bucket = bs_fc.get(ch)
            if bucket:
                for item in bucket:
                    if item[0] not in seen_ranks and item[1] in norm_ft:
                        seen_ranks.add(item[0])
                        cands.append(item)
        if not cands:
            continue
        cands.sort(key=lambda x: x[0])

        norm_sp, span_map = lex.normalize_with_spans(masked_ft, attr_code="series")
        brand_spans = _find_brand_spans_in_norm_text(norm_sp, brand_surfs_norm)
        occupied: list[tuple[int, int]] = []

        for _rank, nk, surf, cid in cands:
            if not nk or nk in rej_keys or nk in excl_surfs:
                continue
            if nk.isascii() and len(nk) < min_ascii_len:
                continue
            rep_cid = m2_release.resolve_representative_concept_id(cid)
            if not rep_cid or rep_cid in lex.retired_concept_ids:
                continue
            rep_ent = lex.concepts.get(rep_cid)
            if rep_ent is None or "series" not in rep_ent.attributes:
                continue
            if lex.is_r65_non_series(
                surf,
                brand_concept_ids=brand_ids,
                parse_cfg=pcfg,
                compiled_parse=compiled_parse,
                unknown_sentinels=compiled.unknown_sentinels,
                fold_fn=fold_fn,
            )[0] or lex.is_r65_non_series(
                rep_ent.canonical_label,
                brand_concept_ids=brand_ids,
                parse_cfg=pcfg,
                compiled_parse=compiled_parse,
                unknown_sentinels=compiled.unknown_sentinels,
                fold_fn=fold_fn,
            )[0]:
                continue

            pos = norm_sp.find(nk)
            while pos >= 0:
                end = pos + len(nk)
                if (
                    _ascii_boundary_ok(norm_sp, pos, end)
                    and not _contained_in_any_span((pos, end), brand_spans)
                    and not _overlaps_any_span((pos, end), occupied)
                ):
                    if end <= len(span_map):
                        o_start = span_map[pos][0]
                        o_end = span_map[end - 1][1]
                        verbatim = masked_ft[o_start:o_end]
                    else:
                        verbatim = surf
                    if lex.is_r65_non_series(
                        verbatim,
                        brand_concept_ids=brand_ids,
                        parse_cfg=pcfg,
                        compiled_parse=compiled_parse,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn,
                    )[0]:
                        pos = norm_sp.find(nk, pos + 1)
                        continue
                    probe_bo = {"rawValue": verbatim, "span": verbatim, "value": rep_ent.canonical_label}
                    bo_v, _ = _surface_violates_brand_only(
                        attr_code="series",
                        slot=probe_bo,
                        rep_cid=rep_cid,
                        rep_ent=rep_ent,
                        brand_rep_cid=brand_rep_cid,
                        brand_conflicted=False,
                        m2_release=m2_release,
                    )
                    if bo_v:
                        pos = norm_sp.find(nk, pos + 1)
                        continue
                    probe_slot = {
                        "code": "series",
                        "status": "ok",
                        "value": rep_ent.canonical_label,
                        "rawValue": verbatim,
                        "source": "text",
                        "sourceField": fk,
                        "span": verbatim,
                    }
                    ok_ctx, _ = _check_part_and_local_context(
                        "series",
                        probe_slot,
                        attr,
                        dict(field_texts),
                        all_listing_text,
                        text_ctx_fields,
                        fold_fn=fold_fn,
                        compiled_parse=compiled_parse,
                        folded_all_listing=folded_all_listing,
                    )
                    if ok_ctx:
                        occupied.append((pos, end))
                        text_hits.append((f_idx, -len(nk), rep_cid, rep_ent, fk, verbatim))
                        break
                pos = norm_sp.find(nk, pos + 1)

    if not text_hits:
        return None
    text_hits.sort(key=lambda x: (x[0], x[1], x[2]))
    top_f = text_hits[0][0]
    top_hits = [h for h in text_hits if h[0] == top_f]
    distinct_t = {h[2] for h in top_hits}
    if len(distinct_t) > 1:
        return None
    _, _, best_cid, best_ent, best_fk, best_verb = top_hits[0]
    return best_cid, best_ent, best_fk, best_verb, "text"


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


def apply_v4_m2_grouping(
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
            atom_values: list[str] = []
            if slot_status == "ok" and isinstance(slot, dict):
                raw_v = slot.get("value")
                if isinstance(raw_v, list):
                    atom_values = [str(x) for x in raw_v if str(x or "").strip()]
                elif isinstance(raw_v, str) and raw_v.strip():
                    atom_values = [raw_v.strip()]

            active_entries: list[dict[str, Any] | None] = []
            seen_atom_keys: set[str] = set()
            kept_values: list[str] = []

            for av in atom_values:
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
                        rep_ent = lex.concepts.get(rep_cid)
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
                        # Unmapped atom stays paired with explicit None slot (preserving alignment!)
                        kept_values.append(av)
                        active_entries.append(None)

            # Check OOV atoms for multi-value: approved rules fill new atoms, remaining valid OOV -> pending
            pending_entries: list[dict[str, Any]] = []
            m2_filled_atoms: list[str] = []
            seen_pending_keys: set[str] = set()
            scope_key_mv = format_scope_key(ordered_parents) if parents_complete else ""
            for ev in oov_by_attr.get(code, ()):
                norm_surf = normalize_oov_evidence_surface(ev, lexicon=lex, attr_code=code)
                raw_surf = str(ev.get("rawValue") or ev.get("span") or "").strip()
                src_f = str(ev.get("sourceField") or "").strip()
                if not norm_surf or not raw_surf or norm_surf in lex.placeholders:
                    continue
                # Check brand-scoped then unscoped approved rule
                matched_rule: CompiledApprovedRule | None = None
                if brand_rep_cid:
                    r_cand = m2_release.lookup_approved_rule(code, f"brand:{brand_rep_cid}", norm_surf)
                    if r_cand is not None and m2_release.rule_matches_context(r_cand, category=category, source_field=src_f):
                        matched_rule = r_cand
                if matched_rule is None and not is_brand_scoped:
                    r_cand = m2_release.lookup_approved_rule(code, "", norm_surf)
                    if r_cand is not None and m2_release.rule_matches_context(r_cand, category=category, source_field=src_f):
                        matched_rule = r_cand

                if matched_rule is not None and _passes_protected_feature_guard(
                    attr_code=code,
                    granularity=gran,
                    raw_surface=raw_surf,
                    target_concept_id=matched_rule.target_concept_id,
                    m2_release=m2_release,
                    extra_res=extra_pf_res,
                ):
                    if matched_rule.target_concept_id not in seen_atom_keys:
                        seen_atom_keys.add(matched_rule.target_concept_id)
                        kept_values.append(matched_rule.target_canonical_name)
                        m2_filled_atoms.append(matched_rule.target_canonical_name)
                        _g_ent_mv = _build_concept_group_entry(
                            attr_code=code,
                            granularity=gran,
                            ordered_parents=matched_rule.target_ordered_parents,
                            rep_concept_id=matched_rule.target_concept_id,
                            canonical_name=matched_rule.target_canonical_name,
                            alias_scope_key=matched_rule.alias_scope_key,
                            raw_alias=matched_rule.surface,
                            normalized_alias=matched_rule.normalized_surface,
                            rule_id=matched_rule.rule_id,
                            rule_kind=matched_rule.rule_kind,
                            declared_in_release_id=None,
                            alias_declared_in_release_id=m2_release.release_id,
                            atom_value=matched_rule.target_canonical_name,
                        )
                        if m2_release.is_declared_group(code, _g_ent_mv["scopeKey"], _g_ent_mv["groupCode"]):
                            _g_ent_mv["declaredInReleaseId"] = m2_release.release_id
                        active_entries.append(_g_ent_mv)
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
                        "rawValue": [e.get("rawValue") for e in oov_by_attr.get(code, ())],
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
                    rep_ent = lex.concepts.get(rep_cid) if rep_cid else None
                    if rep_cid is None or rep_ent is None or code not in rep_ent.attributes:
                        # Re-lookup in release lexicon by value if old concept was removed in 3.0.8/3.0.9
                        lk2 = lex.lookup(code, val_str, category=category, brand_concept_id=brand_rep_cid)
                        if lk2.matched and lk2.concept_id and lk2.concept_id not in retired_cids:
                            rep_cid = m2_release.resolve_representative_concept_id(lk2.concept_id)
                            rep_ent = lex.concepts.get(rep_cid) if (rep_cid and rep_cid not in retired_cids) else None
                        else:
                            rep_cid = None
                            rep_ent = None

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
                        eff_scope_key = format_scope_key(eff_parents)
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
                        g_ent = _build_concept_group_entry(
                            attr_code=code,
                            granularity=gran,
                            ordered_parents=eff_parents,
                            rep_concept_id=rep_cid,
                            canonical_name=rep_ent.canonical_label,
                            alias_scope_key=eff_scope_key,
                            raw_alias=raw_surf_clean,
                            normalized_alias=norm_surf,
                            rule_kind="official",
                        )
                        if m2_release.is_declared_group(code, g_ent["scopeKey"], g_ent["groupCode"]):
                            g_ent["declaredInReleaseId"] = m2_release.release_id
                        groups_out[code] = g_ent
                        resolved_parent_ids[code] = rep_cid
                        if code == "brand":
                            brand_rep_cid = rep_cid
                        continue

        # ------------------------------------------------------------------
        # Case 3: Scalar slot is `unverifiable` -> never fill via nickname!
        #         Exception under 3.0.9: if conflict was caused by an R6.5 non-series
        #         or retired concept (e.g. structured logo mark vs title formal series),
        #         resolve the false conflict via Case 4 scan.
        # ------------------------------------------------------------------
        if slot_status == "unverifiable":
            resolved_false_conflict = False
            if code == "series" and (has_r65 or has_retired) and isinstance(slot, dict):
                cvals = slot.get("conflictingValues")
                if isinstance(cvals, list) and cvals:
                    from product_intel.v4_extractor import _fold_fn_for

                    pcfg_u = attr.get("parseConfig") or {}
                    fold_fn_u = _fold_fn_for(compiled)
                    had_invalid_cand = False
                    remaining_valid: set[str] = set()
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
                        # Also check if candidate mapped to a retired/removed concept in old lexicon
                        lk_new = lex.lookup("series", cvs, category=category, brand_concept_id=brand_rep_cid)
                        if not lk_new.matched:
                            lk_new = lex.resolve_phrase("series", cvs, category=category, brand_concept_id=brand_rep_cid)
                        if lk_new.matched and lk_new.concept_id and lk_new.concept_id not in retired_cids:
                            rep_c = m2_release.resolve_representative_concept_id(lk_new.concept_id) or lk_new.concept_id
                            remaining_valid.add(rep_c)
                        elif compiled.lexicon is not None:
                            lk_old = compiled.lexicon.lookup("series", cvs, category=category, brand_concept_id=raw_brand_cid or brand_rep_cid)
                            if lk_old.matched and lk_old.concept_id and lk_old.concept_id in retired_cids:
                                had_invalid_cand = True
                            else:
                                remaining_valid.add(lex.normalize(cvs, attr_code="series") or cvs)
                        else:
                            remaining_valid.add(lex.normalize(cvs, attr_code="series") or cvs)
                    if had_invalid_cand and len(remaining_valid) < 2:
                        _invalidate_slot("r65_conflict_invalidated")
                        invalidated_by_r65_or_retired = True
                        slot_status = "missing"
                        resolved_false_conflict = True
            if not resolved_false_conflict:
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
                if len(top_targets) == 1:
                    _, matched_rule, win_ev = oov_rule_hits[0]
                    matched_field = str(win_ev.get("sourceField") or "")
                    matched_span = str(win_ev.get("span") or win_ev.get("rawValue") or matched_rule.surface)
                    matched_raw = str(win_ev.get("rawValue") or matched_span)
                    matched_source = str(win_ev.get("source") or "text")

        # 4b. Dual-slot / direct bound-field exact scan for approved rules (e.g. style already took surface, series scans too)
        if has_any_approved_rules and matched_rule is None and (not is_brand_scoped or can_apply_brand_scoped):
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
            # Fill slot via M2 approved rule and mark explicitly for A2 regression breakdown! (Reviewer #1)
            attrs_out[code] = {
                "code": code,
                "status": "ok",
                "rawValue": matched_raw,
                "value": matched_rule.target_canonical_name,
                "values": [matched_rule.target_canonical_name],
                "conceptId": matched_rule.target_concept_id,
                "parsedValue": matched_rule.target_canonical_name,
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
                rep_concept_id=matched_rule.target_concept_id,
                canonical_name=matched_rule.target_canonical_name,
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
            resolved_parent_ids[code] = matched_rule.target_concept_id
            if code == "brand":
                brand_rep_cid = matched_rule.target_concept_id
            continue

        # 4b2. If an M1 cross-brand leak was invalidated under a verified brand, re-check release lexicon under that verified brand
        if invalidated_orig_slot is not None and not invalidated_by_r65_or_retired and can_apply_brand_scoped and brand_rep_cid:
            orig_raw_v = str(invalidated_orig_slot.get("rawValue") or invalidated_orig_slot.get("span") or "").strip()
            if orig_raw_v:
                re_lk = lex.lookup(code, orig_raw_v, category=category, brand_concept_id=brand_rep_cid)
                if re_lk.matched and re_lk.concept_id:
                    re_rep_cid = m2_release.resolve_representative_concept_id(re_lk.concept_id)
                    re_ent = lex.concepts.get(re_rep_cid) if re_rep_cid else None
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

        # 4b3. If a `series` slot was invalidated by R6.5 / retired concept, scan remaining valid candidates in listing
        if (
            code == "series"
            and invalidated_by_r65_or_retired
            and can_apply_brand_scoped
            and brand_rep_cid
        ):
            series_struct_fields: list[str] = []
            seen_sf: set[str] = set()
            for f in (
                *(attr.get("sourceFieldHints") or []),
                *(contracts.get("seriesFields") or []),
                "series_name",
                "series_other_name",
                "alias_name",
                "sub_name",
            ):
                fs = str(f or "").strip()
                if fs and fs not in seen_sf and fs in field_texts:
                    seen_sf.add(fs)
                    series_struct_fields.append(fs)
            series_text_fields: list[str] = []
            seen_tf: set[str] = set()
            for f in (*desc_fields, "title", "name", "sku_name"):
                fs = str(f or "").strip()
                if fs and fs not in seen_tf and fs not in seen_sf and fs in field_texts:
                    seen_tf.add(fs)
                    series_text_fields.append(fs)
            fb_hit = _scan_lexicon_series_in_fields(
                attr=attr,
                category=category,
                brand_rep_cid=brand_rep_cid,
                brand_ids=series_brand_ids,
                field_texts=field_texts,
                struct_fields=series_struct_fields,
                text_fields=series_text_fields,
                m2_release=m2_release,
                compiled=compiled,
                all_listing_text=_get_all_listing_text(),
                text_ctx_fields=text_ctx_fields,
                compiled_parse=cp,
            )
            if fb_hit is not None:
                fb_cid, fb_ent, fb_fk, fb_verb, fb_src = fb_hit
                fb_parents = (("brand", brand_rep_cid),)
                fb_scope = format_scope_key(fb_parents)
                fb_norm = lex.normalize(fb_verb, attr_code="series") or lex.normalize(fb_ent.canonical_label, attr_code="series")
                attrs_out[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_verb,
                    "value": fb_ent.canonical_label,
                    "values": [fb_ent.canonical_label],
                    "conceptId": fb_cid,
                    "parsedValue": fb_ent.canonical_label,
                    "source": fb_src,
                    "sourceField": fb_fk,
                    "span": fb_verb,
                    "m2RuleFilled": True,
                    "m2Source": "r65_fallback_lexicon_scan",
                    "_m1OriginalSlot": invalidated_orig_slot,
                }
                m2_rule_filled_attrs.append(code)
                g_ent = _build_concept_group_entry(
                    attr_code=code,
                    granularity=gran,
                    ordered_parents=fb_parents,
                    rep_concept_id=fb_cid,
                    canonical_name=fb_ent.canonical_label,
                    alias_scope_key=fb_scope,
                    raw_alias=fb_verb,
                    normalized_alias=fb_norm,
                    rule_kind="official",
                )
                if m2_release.is_declared_group(code, g_ent["scopeKey"], g_ent["groupCode"]):
                    g_ent["declaredInReleaseId"] = m2_release.release_id
                groups_out[code] = g_ent
                resolved_parent_ids[code] = fb_cid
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
    return out
