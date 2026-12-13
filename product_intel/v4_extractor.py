"""Domain-agnostic V4 structured-read + single-pass 9B pure-text joint extractor + CPU auditor.

Zero hardcoded product categories, brands, materials, or style terms. Every field
contract, unit table, refinement family, negative-evidence rule, and coarse-category
derivation dictionary is supplied by the compiled V4 profile.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from product_intel.model_client import ModelClient
from product_intel.parsers import normalize_alias_key
from product_intel.v4_lexicon import _LATIN_THEN_CJK_RE, _ascii_boundary_ok
from product_intel.v4_parsers import (
    apply_pre_normalize_patterns,
    apply_text_cleaners,
    check_refinement_relation,
    derive_coarse_category,
    extract_narrative_terms_from_text,
    has_cjk,
    is_coarse_value,
    is_explicit_other,
    is_unknown_value,
    nfkc_clean,
    normalize_loose,
    parse_composite_axis_columns,
    parse_decimal_measure,
    parse_identifier_value,
    parse_multi_value_slot,
    parse_pattern_value,
    resolve_trailing_slot_override,
    text_has_declared_unit,
    verify_span_in_fields,
)
from product_intel.v4_profile import CompiledBranch, CompiledV4Profile
from product_intel.v4_router import format_listing_for_prompt


def _make_missing_slot(code: str, *, reason: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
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
    if reason:
        out["abstainReason"] = reason
    return out


def _make_unverifiable_slot(
    code: str,
    *,
    label: str = "无法判定",
    reason: str | None = None,
    conflicting: list[str] | None = None,
    source_field: str = "",
    span: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "code": code,
        "status": "unverifiable",
        "unverifiableLabel": label,
        "rawValue": None,
        "value": None,
        "values": [],
        "parsedValue": None,
        "source": "conflict",
        "sourceField": source_field,
        "span": span,
    }
    if reason:
        out["abstainReason"] = reason
    if conflicting:
        out["conflictingValues"] = conflicting
    return out


def _fold_fn_for(compiled: CompiledV4Profile) -> Any:
    lex = compiled.lexicon
    extra_map = (compiled.global_config or {}).get("extraTradToSimpMap")
    extra_tbl = (
        str.maketrans({str(k): str(v) for k, v in extra_map.items() if len(str(k)) == 1})
        if isinstance(extra_map, dict) and extra_map
        else None
    )
    if lex is None and extra_tbl is None:
        return None

    def _fold(s: Any) -> str:
        out = str(s or "")
        if not out:
            return out
        if lex is not None:
            out = lex.fold_trad_to_simp(out)
        if extra_tbl is not None:
            out = out.translate(extra_tbl)
        return out

    return _fold


def _resolve_brand_concept_id(
    compiled: CompiledV4Profile,
    branch_cat: str,
    slots_or_cands: dict[str, dict[str, Any]],
) -> str | None:
    if compiled.lexicon is None:
        return None
    b_slot = slots_or_cands.get("brand")
    if not b_slot or b_slot.get("status") != "ok":
        return None
    if b_slot.get("conceptId"):
        return str(b_slot["conceptId"])
    fold_fn = _fold_fn_for(compiled)
    for cand_txt in (b_slot.get("value"), b_slot.get("span"), b_slot.get("rawValue")):
        if not cand_txt or not isinstance(cand_txt, str):
            continue
        variants = [cand_txt]
        if fold_fn is not None:
            folded = fold_fn(cand_txt)
            if folded and folded != cand_txt:
                variants.append(folded)
        for v_txt in variants:
            hit = compiled.lexicon.resolve_phrase(
                "brand",
                v_txt,
                category=branch_cat,
                policy={"enablePhraseResolution": True, "subSplitRegex": r"[/／|｜]+", "allowSubstringScan": False},
            )
            if hit.matched and hit.concept_id:
                return hit.concept_id
    return None


def _check_part_and_local_context(
    code: str,
    slot: dict[str, Any],
    attr: dict[str, Any],
    field_texts: dict[str, str],
    all_listing_text: str,
    desc_fields: set[str],
    fold_fn: Any = None,
) -> tuple[bool, str | None]:
    """Enforce declarative record-level, part-context, and local-context exclusion guards (R2.1/R2.2/R5.1)."""
    if slot.get("status") != "ok":
        return True, None
    pcfg = attr.get("parseConfig") or {}
    folded_all = fold_fn(all_listing_text) if fold_fn is not None else all_listing_text

    # 1. Record-level exclusion (e.g. a record type lacking this physical part)
    for ep in pcfg.get("excludeRecordPatterns") or []:
        if ep and re.search(str(ep), folded_all, flags=re.IGNORECASE):
            return False, "excluded_by_record_pattern"

    source = str(slot.get("source") or "")
    src_field = str(slot.get("sourceField") or "")
    span = str(slot.get("span") or slot.get("value") or "")
    folded_span = fold_fn(nfkc_clean(span)) if fold_fn is not None else nfkc_clean(span)
    folded_field_name = fold_fn(src_field) if fold_fn is not None else src_field

    # 1b. Source-field exclusion (prevent declared source field names from leaking into unrelated slots)
    excl_src_pats = [str(p) for p in (pcfg.get("excludeSourceFieldPatterns") or []) if str(p).strip()]
    if excl_src_pats and folded_field_name:
        if any(re.search(ep, folded_field_name, flags=re.IGNORECASE) for ep in excl_src_pats):
            return False, "excluded_source_field"

    # 2. Part-isolation guard (e.g. part-specific material/color must have part-specific field or local text cue)
    req_part_pats = [str(p) for p in (pcfg.get("requirePartContextPatterns") or []) if str(p).strip()]
    if req_part_pats:
        part_field_pats = [str(p) for p in (pcfg.get("requirePartFieldPatterns") or []) if str(p).strip()]
        hint_fields = {str(h).strip() for h in (pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or []) if str(h).strip()}
        nested_aliases = {normalize_alias_key(str(a)) for a in (pcfg.get("nestedKeyAliases") or []) if str(a).strip()}

        field_ok = False
        if src_field:
            if src_field in hint_fields and src_field not in desc_fields:
                field_ok = True
            elif "." in src_field and normalize_alias_key(src_field.rsplit(".", 1)[-1]) in nested_aliases:
                field_ok = True
            elif any(re.search(fp, folded_field_name, flags=re.IGNORECASE) for fp in (part_field_pats or req_part_pats)):
                field_ok = True
        if not field_ok:
            # Must have part context in span or within window around span in matched field
            win = int(pcfg.get("partContextWindowChars") or 16)
            span_ok = any(re.search(pp, folded_span, flags=re.IGNORECASE) for pp in req_part_pats)
            if not span_ok and src_field and src_field in field_texts and folded_span:
                ftxt = fold_fn(nfkc_clean(field_texts[src_field])) if fold_fn is not None else nfkc_clean(field_texts[src_field])
                f_low = ftxt.casefold()
                s_low = folded_span.casefold()
                pos = 0
                while True:
                    idx = f_low.find(s_low, pos)
                    if idx < 0:
                        break
                    pos = idx + 1
                    w_txt = ftxt[max(0, idx - win) : min(len(ftxt), idx + len(s_low) + win)]
                    if any(re.search(pp, w_txt, flags=re.IGNORECASE) for pp in req_part_pats):
                        span_ok = True
                        break
            if not span_ok:
                return False, "missing_part_context"

    # 3. Local-context exclusion (e.g. secondary-part or adjacent qualifier must not leak into target slot)
    excl_local_pats = [str(p) for p in (pcfg.get("excludeLocalContextPatterns") or []) if str(p).strip()]
    excl_prefix_pats = [str(p) for p in (pcfg.get("excludeLocalPrefixPatterns") or []) if str(p).strip()]
    excl_suffix_pats = [str(p) for p in (pcfg.get("excludeLocalSuffixPatterns") or []) if str(p).strip()]
    excl_span_pats = [str(p) for p in (pcfg.get("excludeSpanPatterns") or []) if str(p).strip()]
    bypass_span_pats = [str(p) for p in (pcfg.get("bypassLocalExcludeIfSpanPatterns") or []) if str(p).strip()]
    cond_local_specs = [c for c in (pcfg.get("conditionalLocalExcludes") or []) if isinstance(c, dict)]
    check_all_src = bool(pcfg.get("checkLocalExcludeAllSources", False))
    if (excl_local_pats or excl_prefix_pats or excl_suffix_pats or excl_span_pats or cond_local_specs) and (
        check_all_src
        or (source == "text" and (not src_field or src_field in desc_fields or src_field == "text"))
    ):
        win = int(pcfg.get("localContextWindowChars") or 8)
        pre_win = int(pcfg.get("localPrefixWindowChars") or 6)
        suf_win = int(pcfg.get("localSuffixWindowChars") or 8)
        excl_res = [re.compile(p, re.IGNORECASE) for p in excl_local_pats]
        pre_res = [re.compile(p, re.IGNORECASE) for p in excl_prefix_pats]
        suf_res = [re.compile(p, re.IGNORECASE) for p in excl_suffix_pats]
        span_res = [re.compile(p, re.IGNORECASE) for p in excl_span_pats]

        if any(rx.search(folded_span) for rx in span_res):
            return False, "excluded_local_context"

        active_cond_rules: list[tuple[list[re.Pattern[str]], list[re.Pattern[str]], int, int]] = []
        for cond in cond_local_specs:
            sp_pats = [str(p) for p in (cond.get("spanPatterns") or []) if str(p).strip()]
            if sp_pats and not any(re.search(sp, folded_span, flags=re.IGNORECASE) for sp in sp_pats):
                continue
            c_pre = [re.compile(str(p), re.IGNORECASE) for p in (cond.get("prefixPatterns") or []) if str(p).strip()]
            c_suf = [re.compile(str(p), re.IGNORECASE) for p in (cond.get("suffixPatterns") or []) if str(p).strip()]
            if c_pre or c_suf:
                active_cond_rules.append(
                    (
                        c_pre,
                        c_suf,
                        int(cond.get("prefixWindowChars") or pre_win),
                        int(cond.get("suffixWindowChars") or suf_win),
                    )
                )

        span_bypasses_local = bool(bypass_span_pats and any(re.search(bp, folded_span, flags=re.IGNORECASE) for bp in bypass_span_pats))
        if not span_bypasses_local:
            span_self_excluded = any(rx.search(folded_span) for rx in excl_res)

            if src_field and src_field in field_texts and folded_span:
                ftxt = fold_fn(nfkc_clean(field_texts[src_field])) if fold_fn is not None else nfkc_clean(field_texts[src_field])
                f_low = ftxt.casefold()
                s_low = folded_span.casefold()
                occ_spans: list[tuple[int, int]] = []
                pos = 0
                while True:
                    idx = f_low.find(s_low, pos)
                    if idx < 0:
                        break
                    pos = idx + 1
                    occ_spans.append((idx, idx + len(s_low)))
                if occ_spans:
                    def _occ_excluded(st_i: int, en_i: int) -> bool:
                        fw = ftxt[max(0, st_i - win) : min(len(ftxt), en_i + win)]
                        bw = ftxt[max(0, st_i - pre_win) : st_i]
                        aw = ftxt[en_i : min(len(ftxt), en_i + suf_win)]
                        if excl_res and any(rx.search(fw) for rx in excl_res):
                            return True
                        if pre_res and any(rx.search(bw) for rx in pre_res):
                            return True
                        if suf_res and any(rx.search(aw) for rx in suf_res):
                            return True
                        for c_pre, c_suf, c_pw, c_sw in active_cond_rules:
                            if c_pre:
                                cbw = ftxt[max(0, st_i - c_pw) : st_i]
                                if any(rx.search(cbw) for rx in c_pre):
                                    return True
                            if c_suf:
                                caw = ftxt[en_i : min(len(ftxt), en_i + c_sw)]
                                if any(rx.search(caw) for rx in c_suf):
                                    return True
                        return False

                    if all(_occ_excluded(st_i, en_i) for st_i, en_i in occ_spans):
                        return False, "excluded_local_context"
                    # If span strictly wraps value (e.g. model cited a broader phrase containing an appearance suffix),
                    # also verify value occurrences inside the cited span against local prefix/suffix exclusions.
                    val_raw = slot.get("value")
                    if (pre_res or suf_res) and isinstance(val_raw, str) and val_raw.strip():
                        folded_val = fold_fn(nfkc_clean(val_raw)) if fold_fn is not None else nfkc_clean(val_raw)
                        v_low = folded_val.casefold()
                        if len(v_low) >= 2 and v_low != s_low and v_low in s_low:
                            inner_occs: list[tuple[int, int]] = []
                            for st_i, en_i in occ_spans:
                                v_pos = st_i
                                while v_pos < en_i:
                                    v_idx = f_low.find(v_low, v_pos, en_i)
                                    if v_idx < 0:
                                        break
                                    inner_occs.append((v_idx, v_idx + len(v_low)))
                                    v_pos = v_idx + 1
                            if inner_occs and all(
                                (pre_res and any(rx.search(ftxt[max(0, is_i - pre_win) : is_i]) for rx in pre_res))
                                or (suf_res and any(rx.search(ftxt[ie_i : min(len(ftxt), ie_i + suf_win)]) for rx in suf_res))
                                for is_i, ie_i in inner_occs
                            ):
                                return False, "excluded_local_context"
                elif span_self_excluded:
                    return False, "excluded_local_context"
            elif span_self_excluded:
                return False, "excluded_local_context"

    return True, None


def _collect_scope_attr_surfaces(
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    field_texts: dict[str, str],
    final_attrs: dict[str, dict[str, Any]],
    binding: dict[str, Any] | None,
    scope_codes: list[str],
    brand_cid: str | None,
    fold_fn: Any = None,
) -> tuple[str, ...]:
    """Collect normalized surfaces of an attribute's scope attributes (e.g. own brand name & aliases)."""
    lex = compiled.lexicon
    contracts = (binding or {}).get("fieldContracts") or {}
    raw_items: list[str] = []

    def _add_with_parts(s: Any) -> None:
        if not isinstance(s, str):
            return
        clean = fold_fn(nfkc_clean(s)) if fold_fn is not None else nfkc_clean(s)
        if not clean:
            return
        raw_items.append(clean)
        for part in re.split(r"[/／|｜()（）【】\[\]]+", clean):
            p = part.strip(" -_·")
            if p and p != clean:
                raw_items.append(p)

    for sc in scope_codes:
        sc_code = str(sc).strip()
        if not sc_code:
            continue
        # 1. Raw binding/hint fields for this scope attribute
        scope_attr = branch.effective_attrs_by_code.get(sc_code)
        hint_fks: list[str] = []
        if scope_attr:
            hint_fks.extend(str(h).strip() for h in (scope_attr.get("sourceFieldHints") or []) if str(h).strip())
        contract_fks = contracts.get(f"{sc_code}Fields")
        if isinstance(contract_fks, list):
            hint_fks.extend(str(h).strip() for h in contract_fks if str(h).strip())
        for fk in dict.fromkeys(hint_fks):
            if fk in field_texts:
                _add_with_parts(field_texts[fk])
        # 2. Extracted slot values for this scope attribute
        sc_slot = final_attrs.get(sc_code)
        if sc_slot and sc_slot.get("status") == "ok":
            for v in (sc_slot.get("value"), sc_slot.get("span"), sc_slot.get("rawValue")):
                _add_with_parts(v)
        # 3. Lexicon surfaces for resolved brand concept
        if sc_code == "brand" and brand_cid and lex is not None:
            for bs in lex.brand_surfaces_for(brand_cid):
                _add_with_parts(bs)

    normed: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        nk = lex.normalize(item) if lex is not None else nfkc_clean(item).casefold()
        if len(nk) < 2:
            continue
        if nk not in seen:
            seen.add(nk)
            normed.append(nk)
        # Also include hyphen/middle-dot variants for multi-word surfaces
        if " " in nk:
            for sep in ("-", "·"):
                alt = nk.replace(" ", sep)
                if alt not in seen:
                    seen.add(alt)
                    normed.append(alt)
    normed.sort(key=lambda s: (-len(s), s))
    return tuple(normed)


def _surface_script_bucket(norm_s: str) -> str:
    has_zh = has_cjk(norm_s)
    has_lat = any(ch.isascii() and ch.isalpha() for ch in norm_s)
    if has_zh and has_lat:
        return "both"
    if has_zh:
        return "cjk"
    return "latin"


def _find_scope_attr_spans_in_norm_text(
    norm_text: str,
    scope_surfaces_norm: tuple[str, ...],
    *,
    target_surfaces_norm: frozenset[str] = frozenset(),
) -> list[tuple[int, int]]:
    """Locate own scope-attribute (brand) character intervals in R9.1-normalized text.

    Consumes at most one Latin and one CJK brand surface in the leading brand prefix block so
    bilingual prefixes are covered without swallowing a repeated series token immediately after.
    """
    if not norm_text or not scope_surfaces_norm:
        return []
    spans: list[tuple[int, int]] = []
    n_len = len(norm_text)

    # 1. Leading brand prefix block (optionally after a leading non-brand bracket tag like [新品])
    pos = 0
    while pos < n_len and norm_text[pos] in " \t/|·-:,":
        pos += 1
    m_lead_tag = re.match(r"^[\[\(][^\]\)]{1,16}[\]\)]\s*", norm_text[pos:])
    if m_lead_tag:
        inner_tag = norm_text[pos + 1 : pos + m_lead_tag.end()].strip("[]() ")
        if inner_tag not in scope_surfaces_norm:
            pos += m_lead_tag.end()

    lead_start: int | None = None
    lead_end: int | None = None
    consumed_buckets: set[str] = set()
    while pos < n_len:
        matched_bs: str | None = None
        for bs in scope_surfaces_norm:
            end_p = pos + len(bs)
            if end_p <= n_len and norm_text.startswith(bs, pos) and _ascii_boundary_ok(norm_text, pos, end_p):
                bucket = _surface_script_bucket(bs)
                if bucket == "both":
                    if "latin" in consumed_buckets and "cjk" in consumed_buckets:
                        continue
                elif bucket in consumed_buckets:
                    continue
                matched_bs = bs
                break
        if matched_bs is None:
            break
        bucket = _surface_script_bucket(matched_bs)
        if bucket == "both":
            consumed_buckets.update(("latin", "cjk"))
        else:
            consumed_buckets.add(bucket)
        if lead_start is None:
            lead_start = pos
        pos += len(matched_bs)
        lead_end = pos
        # Advance across bilingual separator/parens only if another unconsumed brand surface follows
        sep_pos = pos
        while sep_pos < n_len and norm_text[sep_pos] in " \t/|·-()":
            sep_pos += 1
        if sep_pos > pos:
            has_more = False
            for bs in scope_surfaces_norm:
                ep2 = sep_pos + len(bs)
                if ep2 <= n_len and norm_text.startswith(bs, sep_pos) and _ascii_boundary_ok(norm_text, sep_pos, ep2):
                    b2 = _surface_script_bucket(bs)
                    if b2 == "both":
                        if not ("latin" in consumed_buckets and "cjk" in consumed_buckets):
                            has_more = True
                            break
                    elif b2 not in consumed_buckets:
                        has_more = True
                        break
            if has_more:
                pos = sep_pos
            else:
                # Include closing bracket if we opened one inside the leading block
                if pos < n_len and norm_text[pos] == ")" and lead_start is not None and "(" in norm_text[lead_start:pos]:
                    lead_end = pos + 1
                break
    if lead_start is not None and lead_end is not None:
        spans.append((lead_start, lead_end))

    # 2. Non-leading full brand spans (multi-word brand surfaces anywhere, or first single-word when no leading span)
    has_lead = bool(spans)
    for bs in scope_surfaces_norm:
        is_multi_part = any(ch in bs for ch in (" ", "/", "-", "·"))
        if not is_multi_part and (has_lead or bs in target_surfaces_norm):
            continue
        search_from = 0
        while search_from < n_len:
            idx = norm_text.find(bs, search_from)
            if idx < 0:
                break
            end_p = idx + len(bs)
            search_from = idx + 1
            if not _ascii_boundary_ok(norm_text, idx, end_p):
                continue
            if any(b_s <= idx and end_p <= b_e for b_s, b_e in spans):
                continue
            spans.append((idx, end_p))
            if not is_multi_part:
                break

    spans.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    return spans


def _span_invalidly_overlaps_scope(span: tuple[int, int], scope_spans: list[tuple[int, int]]) -> bool:
    """Return True if `span` is contained in or partially splits a scope-attribute (brand) span.

    A valid R6.3 brand-containing entity strictly encloses the entire brand span (e.g. `Brand T`,
    `Lady Brand`, `Brand Brand`), whereas a token inside a brand name is contained in or splits it.
    """
    s, e = span
    for b_s, b_e in scope_spans:
        if max(s, b_s) < min(e, b_e):
            strictly_encloses = s <= b_s and b_e <= e and (e - s) > (b_e - b_s)
            if not strictly_encloses:
                return True
    return False


def _has_occurrence_outside_spans(
    norm_text: str,
    needle: str,
    scope_spans: list[tuple[int, int]],
) -> bool:
    """Return True iff `needle` occurs at an ASCII word boundary in `norm_text` without invalidly overlapping `scope_spans`."""
    if not norm_text or not needle:
        return False
    search_from = 0
    n_len = len(norm_text)
    while search_from < n_len:
        idx = norm_text.find(needle, search_from)
        if idx < 0:
            break
        end = idx + len(needle)
        search_from = idx + 1
        if not _ascii_boundary_ok(norm_text, idx, end):
            continue
        if _span_invalidly_overlaps_scope((idx, end), scope_spans):
            continue
        return True
    return False


def _check_scope_attr_span_guard(
    code: str,
    slot: dict[str, Any],
    attr: dict[str, Any],
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    field_texts: dict[str, str],
    final_attrs: dict[str, dict[str, Any]],
    binding: dict[str, Any] | None,
    brand_cid: str | None,
    fold_fn: Any = None,
) -> tuple[bool, str | None]:
    """Reject text-extracted scoped entity slots whose only match lies inside the product's own brand span."""
    if slot.get("status") != "ok" or slot.get("source") != "text":
        return True, None
    pcfg = attr.get("parseConfig") or {}
    if not pcfg.get("rejectTextOnlyInScopeAttrSpan"):
        return True, None
    scope_codes = [str(sc) for sc in (attr.get("scopeAttrCodes") or []) if str(sc).strip()]
    if not scope_codes:
        return True, None

    scope_surfaces = _collect_scope_attr_surfaces(
        compiled, branch, field_texts, final_attrs, binding, scope_codes, brand_cid, fold_fn=fold_fn
    )
    if not scope_surfaces:
        return True, None

    src_field = str(slot.get("sourceField") or "")
    ftxt = field_texts.get(src_field, "") if src_field else ""
    if not ftxt:
        return True, None

    lex = compiled.lexicon
    norm_fn = (lambda s: lex.normalize(s, attr_code=code)) if lex is not None else (lambda s: nfkc_clean(s).casefold())
    folded_ft = fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt)
    norm_ft = norm_fn(folded_ft)
    if not norm_ft:
        return True, None

    target_surfaces_norm: set[str] = set()
    if lex is not None and brand_cid:
        for tnk, _tsurf, _tcid in lex.brand_scoped_series_surfaces(brand_cid, category=branch.route_canonical_name):
            target_surfaces_norm.add(tnk)

    scope_spans = _find_scope_attr_spans_in_norm_text(
        norm_ft, scope_surfaces, target_surfaces_norm=frozenset(target_surfaces_norm)
    )
    if not scope_spans:
        return True, None

    # Gather candidate needles representing this slot (value, non-brand span, and resolved concept surfaces)
    val_str = str(slot.get("value") or "").strip()
    span_str = str(slot.get("span") or "").strip()
    needles: list[str] = []
    seen_n: set[str] = set()

    def _add_needle(raw_s: str) -> None:
        nk = norm_fn(fold_fn(raw_s) if fold_fn is not None else raw_s)
        if nk and nk not in seen_n:
            seen_n.add(nk)
            needles.append(nk)

    if val_str:
        _add_needle(val_str)
    if span_str:
        sp_nk = norm_fn(fold_fn(span_str) if fold_fn is not None else span_str)
        if sp_nk and sp_nk not in scope_surfaces:
            _add_needle(span_str)
    if lex is not None and val_str:
        cid = slot.get("conceptId")
        if not cid:
            h_probe = lex.lookup(code, val_str, category=branch.route_canonical_name, brand_concept_id=brand_cid)
            if h_probe.matched:
                cid = h_probe.concept_id
        if cid and cid in lex.concepts:
            for sf in lex.concepts[cid].surfaces:
                _add_needle(sf)

    if not needles:
        return True, None
    # Check if ANY needle occurs in `norm_ft` outside the own-brand spans
    if any(_has_occurrence_outside_spans(norm_ft, nd, scope_spans) for nd in needles):
        return True, None
    # Only reject when the slot actually touches/lives inside a scope-attr span (avoid rejecting valid synonyms not literally in field)
    scope_tokens: set[str] = set(scope_surfaces)
    for bs in scope_surfaces:
        for tok in re.split(r"[\s/\-·&|]+", bs):
            if len(tok) >= 2:
                scope_tokens.add(tok)
    touches_scope = any(nd in scope_tokens or any(nd in bs for bs in scope_surfaces) for nd in needles)
    if touches_scope or (span_str and norm_fn(fold_fn(span_str) if fold_fn is not None else span_str) in scope_tokens):
        return False, "within_scope_attr_span"
    return True, None


def _check_cross_attr_span_exclusion(
    slot: dict[str, Any],
    attr: dict[str, Any],
    final_attrs: dict[str, dict[str, Any]],
    field_texts: dict[str, str],
    fold_fn: Any = None,
) -> tuple[bool, str | None]:
    """Declarative cross-attribute span containment guard (prevents compound slot spans leaking into sibling slots)."""
    if slot.get("status") != "ok":
        return True, None
    pcfg = attr.get("parseConfig") or {}
    cfg = pcfg.get("excludeIfContainedInAttrSpan")
    if not isinstance(cfg, dict):
        return True, None
    target_code = str(cfg.get("attr") or "").strip()
    if not target_code:
        return True, None
    target_slot = final_attrs.get(target_code)
    if not target_slot or target_slot.get("status") != "ok":
        return True, None
    if cfg.get("onlyWhenTargetIsNonDerived", True) and target_slot.get("source") == "derived":
        return True, None

    s_span_raw = str(slot.get("span") or slot.get("value") or "").strip()
    t_span_raw = str(target_slot.get("span") or target_slot.get("value") or "").strip()
    if not s_span_raw or not t_span_raw:
        return True, None
    s_span = fold_fn(nfkc_clean(s_span_raw)) if fold_fn is not None else nfkc_clean(s_span_raw)
    t_span = fold_fn(nfkc_clean(t_span_raw)) if fold_fn is not None else nfkc_clean(t_span_raw)

    skip_pats = [str(p) for p in (cfg.get("skipIfSpanMatchesPatterns") or []) if str(p).strip()]
    if skip_pats and any(re.search(sp, s_span, flags=re.IGNORECASE) for sp in skip_pats):
        return True, None
    excl_t_pats = [str(p) for p in (cfg.get("excludeTargetSpanPatterns") or []) if str(p).strip()]
    if excl_t_pats and any(re.search(ep, t_span, flags=re.IGNORECASE) for ep in excl_t_pats):
        return True, None

    s_loose = normalize_loose(s_span)
    t_loose = normalize_loose(t_span)
    if not s_loose or not t_loose or s_loose not in t_loose:
        return True, None

    strict_super = len(t_loose) > len(s_loose)
    req_t_pats = [str(p) for p in (cfg.get("requireTargetSpanPatterns") or []) if str(p).strip()]
    t_pat_hit = bool(req_t_pats and any(re.search(tp, t_span, flags=re.IGNORECASE) for tp in req_t_pats))
    t_cids = {str(c).strip() for c in (cfg.get("orTargetConceptIds") or []) if str(c).strip()}
    t_cid_hit = bool(t_cids and str(target_slot.get("conceptId") or "") in t_cids)
    t_field_pats = [str(p) for p in (cfg.get("orTargetFieldPatterns") or []) if str(p).strip()]
    t_src_field = str(target_slot.get("sourceField") or "")
    t_field_hit = bool(t_field_pats and t_src_field and any(re.search(fp, t_src_field, flags=re.IGNORECASE) for fp in t_field_pats))

    if not (strict_super or t_pat_hit or t_cid_hit or t_field_hit):
        return True, None

    s_src_field = str(slot.get("sourceField") or "")
    if s_src_field and s_src_field in field_texts:
        ftxt = fold_fn(nfkc_clean(field_texts[s_src_field])) if fold_fn is not None else nfkc_clean(field_texts[s_src_field])
        rem_ftxt = re.sub(re.escape(t_span), " ", ftxt, flags=re.IGNORECASE)
        if s_loose in normalize_loose(rem_ftxt):
            return True, None
        return False, "contained_in_other_attr_span"

    return False, "contained_in_other_attr_span"


def _normalize_slot_with_lexicon(
    compiled: CompiledV4Profile,
    branch_cat: str,
    attr: dict[str, Any],
    slot: dict[str, Any],
    *,
    brand_cid: str | None = None,
) -> dict[str, Any]:
    """Normalize and gate an extracted slot strictly against the configured public lexicon."""
    lex = compiled.lexicon
    if lex is None or slot.get("status") != "ok":
        return slot
    code = str(attr["code"])
    pcfg = attr.get("parseConfig") or {}
    lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
    multi = bool(attr.get("multiValue"))

    # 1. Open-value attributes validated against open_value_rules.json
    if lex.is_open_value_attr(code):
        raw_v = slot.get("value")
        if raw_v is None or not isinstance(raw_v, str):
            return _make_missing_slot(code, reason="invalid_open_type")
        ok, _cleaned, reason = lex.validate_open_value(
            code,
            raw_v,
            strip_prefix_regex=pcfg.get("openStripPrefixRegex"),
            strip_trailing_token_regex=pcfg.get("openStripTrailingTokenRegex"),
        )
        if not ok:
            return _make_missing_slot(code, reason=f"invalid_open_value:{reason}")
        rej_attrs = pcfg.get("rejectLexiconConceptAttrs") or []
        if rej_attrs:
            nk = lex.normalize(raw_v, attr_code=code)
            if nk in lex.attr_norm_keys(rej_attrs):
                return _make_missing_slot(code, reason="open_value_matches_concept_word")
        return slot

    # 2. Multi-value closed attributes (e.g. functions)
    if multi:
        vals_in = slot.get("values") if isinstance(slot.get("values"), list) else []
        canon_vals: list[str] = []
        cid_list: list[str] = []
        seen_cids: set[str] = set()
        for item in vals_in:
            h = lex.resolve_phrase(code, item, category=branch_cat, policy=lex_pol)
            if h.matched and h.concept_id and h.canonical_label:
                if h.concept_id not in seen_cids:
                    seen_cids.add(h.concept_id)
                    cid_list.append(h.concept_id)
                    canon_vals.append(h.canonical_label)
                continue
            for sh in lex.scan_multi_concepts(code, str(item), category=branch_cat, policy=lex_pol):
                if sh.concept_id and sh.canonical_label and sh.concept_id not in seen_cids:
                    seen_cids.add(sh.concept_id)
                    cid_list.append(sh.concept_id)
                    canon_vals.append(sh.canonical_label)
        if not canon_vals:
            return _make_missing_slot(code, reason="oov_multi_dropped")
        slot["value"] = canon_vals
        slot["values"] = canon_vals
        slot["parsedValue"] = canon_vals
        slot["conceptIds"] = cid_list
        return slot

    # 3. Scalar closed attributes
    val_str = str(slot.get("value") or "").strip()
    if not val_str:
        return _make_missing_slot(code, reason="empty_value")

    rej_lex_attrs = pcfg.get("rejectLexiconAttrs") or []
    if rej_lex_attrs:
        # Reject pure category/style/brand words ONLY if they are not an exact valid concept for THIS attr+brand
        direct_self = lex.lookup(code, val_str, category=branch_cat, brand_concept_id=brand_cid)
        if not direct_self.matched:
            nk_val = lex.normalize(val_str, attr_code=code)
            if nk_val in lex.attr_norm_keys(rej_lex_attrs):
                return _make_missing_slot(code, reason="rejected_lexicon_attr_word")

    preserve_surface = bool(lex_pol.get("preserveMatchedSurface", False))
    fold_fn = _fold_fn_for(compiled)
    hit = lex.resolve_phrase(code, val_str, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)
    if not hit.matched and fold_fn is not None:
        folded_val = fold_fn(val_str)
        if folded_val and folded_val != val_str:
            hit = lex.resolve_phrase(code, folded_val, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)

    # Declarative R6.2 trailing CJK gloss stripping (e.g. `<LatinOfficial><TrailingCjkGloss>` -> `<LatinOfficial>`)
    gloss_hit = lex.resolve_latin_cjk_gloss(
        code,
        fold_fn(val_str) if fold_fn is not None else val_str,
        category=branch_cat,
        brand_concept_id=brand_cid,
        policy=lex_pol,
    )
    if gloss_hit is not None and gloss_hit.matched:
        hit = gloss_hit

    # R6.3: When scoped to a known brand, try stripping Latin/CJK own-brand prefix with R6.3 guards.
    # If `preferBrandStrippedLexiconHit` is enabled (e.g. BrandPrefix SeriesName -> SeriesName), prefer the stripped hit when valid.
    if brand_cid and pcfg.get("stripParentAttrPrefix"):
        b_surfaces = list(lex.brand_surfaces_for(brand_cid))
        if b_surfaces:
            stripped_res = apply_text_cleaners(
                val_str,
                {**pcfg, "stripLatinParentPrefix": True},
                parent_values=b_surfaces,
                unknown_sentinels=compiled.unknown_sentinels,
                fold_fn=lex.fold_trad_to_simp,
            )
            if stripped_res["status"] == "ok" and stripped_res.get("value") and stripped_res["value"] != val_str:
                stripped_hit = lex.resolve_phrase(
                    code,
                    stripped_res["value"],
                    category=branch_cat,
                    brand_concept_id=brand_cid,
                    policy=lex_pol,
                )
                stripped_gloss = lex.resolve_latin_cjk_gloss(
                    code,
                    stripped_res["value"],
                    category=branch_cat,
                    brand_concept_id=brand_cid,
                    policy=lex_pol,
                )
                if stripped_gloss is not None and stripped_gloss.matched:
                    stripped_hit = stripped_gloss
                if stripped_hit.matched and (not hit.matched or lex_pol.get("preferBrandStrippedLexiconHit", True)):
                    hit = stripped_hit

    hit_overridden_from_span = False
    # Also try rawValue / span if primary value failed (e.g. bilingual brand typo or stripped descriptive phrase)
    if not hit.matched and lex_pol.get("tryRawValueFallback", True):
        raw_v = slot.get("rawValue")
        if isinstance(raw_v, str) and raw_v.strip() and raw_v.strip() != val_str:
            hit = lex.resolve_phrase(code, raw_v.strip(), category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)
            raw_gloss = lex.resolve_latin_cjk_gloss(
                code,
                fold_fn(raw_v.strip()) if fold_fn is not None else raw_v.strip(),
                category=branch_cat,
                brand_concept_id=brand_cid,
                policy=lex_pol,
            )
            if raw_gloss is not None and raw_gloss.matched:
                hit = raw_gloss
    if not hit.matched and lex_pol.get("trySpanFallback", True):
        sp_v = str(slot.get("span") or "").strip()
        if sp_v and sp_v != val_str:
            hit = lex.resolve_phrase(code, sp_v, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)
            if hit.matched:
                hit_overridden_from_span = True

    if hit.matched and hit.concept_id and hit.canonical_label:
        # Prevent upward hypernym collapse (or enforce first-listed on composite span) for specific/composite slots
        # (never override intentionally derived coarse slots or explicit delimited-list first items).
        gran = str((attr.get("groupingConfig") or {}).get("granularity") or "").strip().lower()
        sp_v = str(slot.get("span") or "").strip()
        if (
            slot.get("source") != "derived"
            and not slot.get("fromDelimitedList")
            and gran in ("specific", "composite")
            and sp_v
            and sp_v != val_str
        ):
            sp_folded = fold_fn(sp_v) if fold_fn is not None else sp_v
            sp_hit = lex.resolve_phrase(code, sp_folded, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)
            if (
                not sp_hit.matched
                and lex_pol.get("strictFirstItemOnComposite")
                and sp_hit.reason == "composite_first_item_oov"
            ):
                return _make_missing_slot(code, reason="lexicon_composite_first_item_oov")
            if sp_hit.matched and sp_hit.concept_id and sp_hit.canonical_label:
                if lex.is_descendant(sp_hit.concept_id, hit.concept_id):
                    hit = sp_hit
                    hit_overridden_from_span = True
                elif (
                    lex_pol.get("preferLongerEnclosingSurface")
                    and sp_hit.concept_id != hit.concept_id
                ):
                    val_nk = lex.normalize(hit.matched_surface or val_str, attr_code=code)
                    sp_nk = lex.normalize(sp_hit.matched_surface or sp_folded, attr_code=code)
                    if val_nk and sp_nk and len(sp_nk) > len(val_nk) and val_nk in sp_nk:
                        hit = sp_hit
                        hit_overridden_from_span = True
                if (
                    not hit_overridden_from_span
                    and lex_pol.get("preferSpanFirstListedOnComposite")
                    and sp_hit.concept_id != hit.concept_id
                    and not lex.are_hierarchically_related(sp_hit.concept_id, hit.concept_id)
                ):
                    hit = sp_hit
                    hit_overridden_from_span = True

        if preserve_surface and not hit_overridden_from_span:
            # Keep clean exact synonym surface (e.g. CJK brand short name) iff it directly resolves to same concept
            direct_chk = lex.lookup(code, val_str, category=branch_cat, brand_concept_id=brand_cid)
            out_label = val_str if (direct_chk.matched and direct_chk.concept_id == hit.concept_id) else hit.canonical_label
        else:
            out_label = hit.canonical_label
        slot["value"] = out_label
        slot["values"] = [out_label]
        slot["conceptId"] = hit.concept_id
        if hit_overridden_from_span:
            slot["rawValue"] = hit.matched_surface or out_label
        if slot.get("source") != "derived":
            cur_parsed = slot.get("parsedValue")
            if isinstance(cur_parsed, dict):
                if "category" in cur_parsed:
                    cur_parsed["category"] = out_label
                    if hit_overridden_from_span:
                        cur_parsed["sourceValue"] = slot["rawValue"]
            else:
                slot["parsedValue"] = out_label
        return slot

    return _make_missing_slot(code, reason=f"lexicon_{hit.reason}")


def _check_refinement_with_lexicon(
    compiled: CompiledV4Profile,
    branch_cat: str,
    attr_code: str,
    structured_val: str,
    text_val: str,
    parse_cfg: dict[str, Any],
    *,
    brand_cid: str | None = None,
) -> str:
    """Hierarchy-aware refinement check using public lexicon DAG when available, falling back to config rules."""
    lex = compiled.lexicon
    if lex is not None and not lex.is_open_value_attr(attr_code):
        lex_pol = dict(parse_cfg.get("lexiconResolvePolicy") or {})

        def _resolve_one(raw_v: str) -> Any:
            if lex_pol.get("preferLatinOverCjkGlossMode") or lex_pol.get("stripTrailingCjkGlossOnOov"):
                gh = lex.resolve_latin_cjk_gloss(
                    attr_code, raw_v, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol
                )
                if gh is not None and gh.matched and gh.concept_id:
                    return gh
            return lex.resolve_phrase(attr_code, raw_v, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol)

        hs = _resolve_one(structured_val)
        ht = _resolve_one(text_val)
        if hs.matched and ht.matched and hs.concept_id and ht.concept_id:
            if hs.concept_id == ht.concept_id:
                return "same"
            if lex.is_descendant(ht.concept_id, hs.concept_id):
                return "refines"
            if lex.is_ancestor(ht.concept_id, hs.concept_id):
                return "same"
            if parse_cfg.get("preferLongerTextSeriesMatch") or parse_cfg.get("preferSplitSubSeriesMatch"):
                ent_s = lex.concepts.get(hs.concept_id)
                ent_t = lex.concepts.get(ht.concept_id)
                if ent_s is not None and ent_t is not None:
                    s_lbl = ent_s.canonical_label
                    t_lbl = ent_t.canonical_label
                    s_nks = {lex.normalize(s_lbl, attr_code=attr_code)} | {
                        lex.normalize(sf, attr_code=attr_code)
                        for sf in ent_s.surfaces
                        if not (_LATIN_THEN_CJK_RE.fullmatch(sf.strip()) and not has_cjk(s_lbl))
                    }
                    t_nks = {lex.normalize(t_lbl, attr_code=attr_code)} | {
                        lex.normalize(sf, attr_code=attr_code)
                        for sf in ent_t.surfaces
                        if not (_LATIN_THEN_CJK_RE.fullmatch(sf.strip()) and not has_cjk(t_lbl))
                    }
                    s_nks.discard("")
                    t_nks.discard("")
                    t_is_gloss = not has_cjk(s_lbl) and has_cjk(t_lbl) and bool(_LATIN_THEN_CJK_RE.fullmatch(t_lbl.strip()))
                    if not t_is_gloss and any(
                        tn.startswith(sn + " ") or tn.startswith(sn + "-")
                        for sn in s_nks
                        for tn in t_nks
                        if len(sn) >= 2
                    ):
                        return "refines"
                    if any(
                        sn.startswith(tn + " ") or sn.startswith(tn + "-")
                        for sn in s_nks
                        for tn in t_nks
                        if len(tn) >= 2
                    ):
                        return "same"
            if check_refinement_relation(structured_val, text_val, parse_cfg) == "refines":
                return "refines"
            return "conflict"
        if hs.matched and hs.concept_id and not ht.matched and parse_cfg.get("conflictMarksUnverifiable"):
            # An OOV text fragment does not prove conflict with a verified lexicon concept
            return "same"
    return check_refinement_relation(structured_val, text_val, parse_cfg)


def _parse_slot_value(
    attr: dict[str, Any],
    raw_val: Any,
    compiled: CompiledV4Profile,
    *,
    branch_cat: str = "",
    brand_cid: str | None = None,
    span: str = "",
    source_field: str = "",
    implied_unit: str = "",
    parent_values: list[str] | None = None,
    from_structured: bool = False,
) -> dict[str, Any]:
    """Dispatch deterministic CPU parsing strictly from attr valueType & parseConfig."""
    code = str(attr.get("code") or "")
    pcfg = attr.get("parseConfig") or {}
    vtype = str(attr.get("valueType") or "text").strip().lower()
    multi = bool(attr.get("multiValue"))
    fold_fn = _fold_fn_for(compiled)

    if multi:
        vals = parse_multi_value_slot(
            raw_val,
            pcfg,
            unknown_sentinels=compiled.unknown_sentinels,
            default_negative_sentinels=compiled.default_negative_sentinels,
            explicit_other_tokens=compiled.explicit_other_tokens,
        )
        if compiled.lexicon is not None and raw_val is not None:
            # Also scan narrative/joined multi-value text via public lexicon so no standard concepts are dropped
            lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
            items_in = raw_val if isinstance(raw_val, list) else [raw_val]
            lex_vals: list[str] = []
            seen_cids: set[str] = set()
            for item in [*vals, *[str(x) for x in items_in if x is not None]]:
                h = compiled.lexicon.resolve_phrase(code, item, category=branch_cat or None, policy=lex_pol)
                if h.matched and h.concept_id and h.canonical_label:
                    if h.concept_id not in seen_cids:
                        seen_cids.add(h.concept_id)
                        lex_vals.append(h.canonical_label)
                else:
                    for sh in compiled.lexicon.scan_multi_concepts(code, str(item), category=branch_cat or None, policy=lex_pol):
                        if sh.concept_id and sh.canonical_label and sh.concept_id not in seen_cids:
                            seen_cids.add(sh.concept_id)
                            lex_vals.append(sh.canonical_label)
            vals = lex_vals
        if not vals:
            return {"status": "missing", "value": None, "values": [], "parsedValue": [], "warning": "empty_multi"}
        return {"status": "ok", "value": vals, "values": vals, "parsedValue": vals, "warning": None}

    if is_unknown_value(
        raw_val,
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        attr_parse_cfg=pcfg,
    ):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": "unknown_sentinel"}

    if is_explicit_other(raw_val, compiled.explicit_other_tokens):
        return {"status": "explicit_other", "value": None, "values": [], "parsedValue": None, "warning": "explicit_other"}

    measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
    if measure_kind in ("scalar", "multi_axis") or vtype == "numeric":
        res = parse_decimal_measure(raw_val, pcfg, implied_unit=implied_unit)
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        if res["status"] == "unverifiable":
            return {
                "status": "unverifiable",
                "unverifiableLabel": res.get("unverifiableLabel") or "无法判定",
                "value": None,
                "values": [],
                "parsedValue": None,
                "warning": res.get("warning"),
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    if measure_kind == "pattern":
        res = parse_pattern_value(
            raw_val,
            pcfg,
            span=span,
            source_field=source_field,
            from_structured=from_structured,
        )
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        if res["status"] == "unverifiable":
            return {
                "status": "unverifiable",
                "unverifiableLabel": res.get("unverifiableLabel") or "无法判定",
                "value": None,
                "values": [],
                "parsedValue": None,
                "warning": res.get("warning"),
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    if vtype == "identifier":
        res = parse_identifier_value(raw_val, pcfg, from_structured=from_structured)
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    # Compute protected norms & optional extra category/style suffixes from public lexicon (R6.2/R6.3)
    protected_norms: frozenset[str] = frozenset()
    extra_suffixes: tuple[str, ...] | None = None
    if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
        raw_clean = nfkc_clean(raw_val)
        folded_raw = fold_fn(raw_clean) if fold_fn is not None else raw_clean
        direct_hit = compiled.lexicon.lookup(code, folded_raw, category=branch_cat or None, brand_concept_id=brand_cid)
        if direct_hit.matched:
            protected_norms = frozenset({normalize_alias_key(folded_raw), normalize_alias_key(raw_clean)})
        sfx_attrs = pcfg.get("stripLexiconSuffixAttrs") or []
        if sfx_attrs:
            extra_suffixes = compiled.lexicon.attr_raw_surfaces(sfx_attrs)

    res = apply_text_cleaners(
        raw_val,
        pcfg,
        parent_values=parent_values,
        span=span,
        source_field=source_field,
        unknown_sentinels=compiled.unknown_sentinels,
        protected_norms=protected_norms,
        extra_strip_suffixes=extra_suffixes,
        fold_fn=fold_fn,
    )
    if res["status"] != "ok" or not res.get("value"):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}
    if is_unknown_value(
        res["value"],
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        attr_parse_cfg=pcfg,
    ):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": "unknown_after_clean"}
    return {
        "status": "ok",
        "value": res["value"],
        "values": [res["value"]],
        "parsedValue": res.get("parsedValue"),
        "warning": None,
    }


def _extract_structured_candidates(
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    raw_item: dict[str, Any] | None,
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    binding: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Read direct structured fields & nested KV entries according to attribute & dataset contracts.

    Returns `(candidates_by_code, consumed_fields)`.
    Each candidate entry carries `locked: bool` (False means refinable by 9B text pass).
    """
    candidates: dict[str, dict[str, Any]] = {}
    consumed_fields: set[str] = set()
    contracts = (binding or {}).get("fieldContracts") or {}
    comp_axis_contracts = contracts.get("compositeAxisContracts") or {}

    # Build normalized nested lookup preserving field path
    nested_lookup: dict[str, tuple[str, str]] = {}
    for fk, fv in field_texts.items():
        if "." in fk:
            leaf = fk.rsplit(".", 1)[-1]
            nk = normalize_alias_key(leaf)
            if nk and nk not in nested_lookup:
                nested_lookup[nk] = (fk, fv)
    for nk_raw, nv in nested_kv.items():
        nk = normalize_alias_key(nk_raw)
        if nk and nk not in nested_lookup:
            nested_lookup[nk] = (nk_raw, nv)

    branch_cat = branch.route_canonical_name
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        struct_mode = str(pcfg.get("structuredMode") or "lock").strip().lower()
        if struct_mode == "none":
            continue

        # 1. Check dataset compositeAxisContracts (e.g. separate numeric axis columns with declared impliedUnit)
        if isinstance(raw_item, dict) and code in comp_axis_contracts:
            acontract = comp_axis_contracts[code]
            allowed_branches = acontract.get("branchCategories") or []
            if not allowed_branches or branch_cat in allowed_branches:
                axis_res = parse_composite_axis_columns(raw_item, acontract, pcfg)
                if axis_res is not None and axis_res.get("status") == "ok":
                    src_fields = axis_res.get("sourceFields") or []
                    consumed_fields.update(src_fields)
                    candidates[code] = {
                        "status": "ok",
                        "rawValue": axis_res.get("rawSpan"),
                        "value": axis_res["value"],
                        "values": [axis_res["value"]],
                        "parsedValue": axis_res.get("parsedValue"),
                        "source": "structured",
                        "sourceField": "+".join(src_fields),
                        "span": str(axis_res.get("rawSpan") or ""),
                        "locked": True,
                    }
                    continue

        # 2. Check direct top-level sourceFieldHints / preferFieldOrder
        hint_fields = list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
        found_raw: Any = None
        found_field: str = ""
        found_parsed: dict[str, Any] | None = None

        if isinstance(raw_item, dict):
            for hf in hint_fields:
                fk = str(hf).strip()
                if not fk or fk not in raw_item:
                    continue
                val = raw_item.get(fk)
                if is_unknown_value(
                    val,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ):
                    continue
                if is_explicit_other(val, compiled.explicit_other_tokens):
                    continue
                parsed = _parse_slot_value(
                    attr,
                    val,
                    compiled,
                    branch_cat=branch_cat,
                    span=nfkc_clean(val),
                    source_field=fk,
                    from_structured=True,
                )
                if parsed["status"] in ("ok", "unverifiable"):
                    found_raw = val
                    found_field = fk
                    found_parsed = parsed
                    break

        # 3. Check nestedKeyAliases in flattened nested maps / labeled text fields
        if found_raw is None:
            for alias in pcfg.get("nestedKeyAliases") or []:
                hit = nested_lookup.get(normalize_alias_key(str(alias)))
                if hit is None:
                    continue
                fk, fv = hit
                if is_unknown_value(
                    fv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ):
                    continue
                if is_explicit_other(fv, compiled.explicit_other_tokens):
                    continue
                parsed = _parse_slot_value(
                    attr,
                    fv,
                    compiled,
                    branch_cat=branch_cat,
                    span=fv,
                    source_field=fk,
                    from_structured=True,
                )
                if parsed["status"] in ("ok", "unverifiable"):
                    found_raw = fv
                    found_field = fk
                    found_parsed = parsed
                    break

        if found_raw is None or found_parsed is None:
            continue

        if found_parsed["status"] == "unverifiable":
            consumed_fields.add(found_field)
            candidates[code] = {
                "status": "unverifiable",
                "unverifiableLabel": found_parsed.get("unverifiableLabel") or "无法判定",
                "rawValue": found_raw,
                "value": None,
                "values": [],
                "parsedValue": None,
                "source": "structured",
                "sourceField": found_field,
                "span": nfkc_clean(found_raw),
                "locked": True,
                "abstainReason": found_parsed.get("warning"),
            }
            continue

        consumed_fields.add(found_field)
        val_out = found_parsed["value"]
        # Determine lock vs refinable/merge/conflict-check purely from config & public lexicon hierarchy
        is_scalar_str = isinstance(val_out, str)
        coarse_flag = is_scalar_str and is_coarse_value(val_out, pcfg)
        secondary_struct_set = {
            normalize_alias_key(str(x))
            for x in (pcfg.get("secondaryStructuredValues") or [])
            if str(x).strip()
        }
        is_secondary_struct = False
        if is_scalar_str and secondary_struct_set:
            if normalize_alias_key(val_out) in secondary_struct_set:
                is_secondary_struct = True
        if is_scalar_str and compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
            lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
            lhit = compiled.lexicon.resolve_phrase(code, val_out, category=branch_cat, policy=lex_pol)
            if lhit.matched and lhit.concept_id:
                if lhit.canonical_label:
                    if not coarse_flag and is_coarse_value(lhit.canonical_label, pcfg):
                        coarse_flag = True
                    if secondary_struct_set and normalize_alias_key(lhit.canonical_label) in secondary_struct_set:
                        is_secondary_struct = True
                if not coarse_flag and pcfg.get("refineViaLexiconHierarchy") and compiled.lexicon.descendants_of(lhit.concept_id):
                    coarse_flag = True
        check_conflict = bool(pcfg.get("checkTextConflict", False))
        should_lock = (struct_mode in ("lock", "refinable")) and not coarse_flag and not check_conflict and not is_secondary_struct

        candidates[code] = {
            "status": "ok",
            "rawValue": found_raw,
            "value": val_out,
            "values": found_parsed["values"],
            "parsedValue": found_parsed.get("parsedValue"),
            "source": "structured",
            "sourceField": found_field,
            "span": nfkc_clean(found_raw) if not isinstance(found_raw, list) else "、".join(nfkc_clean(x) for x in found_raw),
            "locked": should_lock,
            "isCoarse": coarse_flag,
            "isSecondaryStructured": is_secondary_struct,
        }

    # Pass 2 on structured candidates: strip parent prefix (e.g. scoped child entity using full brand aliases from lexicon)
    # If stripping the parent prefix leaves a sentinel/rejected token, drop the candidate cleanly!
    brand_cid_struct = _resolve_brand_concept_id(compiled, branch_cat, candidates)
    rejected_struct_fields: set[str] = set()
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if not pcfg.get("stripParentAttrPrefix") or code not in candidates:
            continue
        cand = candidates[code]
        if cand.get("status") != "ok" or not isinstance(cand.get("value"), str):
            continue
        parent_vals: list[str] = []
        for sc in attr.get("scopeAttrCodes") or []:
            sc_code = str(sc)
            pc = candidates.get(sc_code)
            if pc and pc.get("status") == "ok" and isinstance(pc.get("value"), str):
                parent_vals.append(pc["value"])
                if pc.get("span"):
                    parent_vals.append(str(pc["span"]))
            if sc_code == "brand" and brand_cid_struct and compiled.lexicon is not None:
                parent_vals.extend(compiled.lexicon.brand_surfaces_for(brand_cid_struct))
        if parent_vals:
            re_parsed = _parse_slot_value(
                attr,
                cand["value"],
                compiled,
                branch_cat=branch_cat,
                brand_cid=brand_cid_struct,
                span=cand.get("span", ""),
                source_field=str(cand.get("sourceField") or ""),
                parent_values=parent_vals,
                from_structured=True,
            )
            if re_parsed["status"] == "ok" and re_parsed.get("value"):
                cand["value"] = re_parsed["value"]
                cand["values"] = re_parsed["values"]
            else:
                src_fk = str(cand.get("sourceField") or "")
                candidates.pop(code, None)
                if src_fk:
                    consumed_fields.discard(src_fk)
                    rejected_struct_fields.add(src_fk)

    # Also track structured fields whose raw value was rejected as noise/placeholder across ALL referencing attributes
    field_ref_counts: dict[str, int] = {}
    field_reject_counts: dict[str, int] = {}
    desc_field_set = set(contracts.get("descriptiveTextFields") or [])
    if isinstance(raw_item, dict):
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            pcfg = attr.get("parseConfig") or {}
            hint_fields = list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
            for hf in hint_fields:
                fk = str(hf).strip()
                if not fk or fk not in raw_item or fk in desc_field_set:
                    continue
                field_ref_counts[fk] = field_ref_counts.get(fk, 0) + 1
                if code in candidates and candidates[code].get("sourceField") == fk:
                    continue
                rv = raw_item.get(fk)
                if rv is None or nfkc_clean(rv) == "":
                    continue
                if is_unknown_value(
                    rv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ) or is_explicit_other(rv, compiled.explicit_other_tokens):
                    field_reject_counts[fk] = field_reject_counts.get(fk, 0) + 1
                    continue
                chk = _parse_slot_value(attr, rv, compiled, span=nfkc_clean(rv), source_field=fk, from_structured=True)
                if chk["status"] != "ok":
                    field_reject_counts[fk] = field_reject_counts.get(fk, 0) + 1
        for fk, rcnt in field_reject_counts.items():
            if rcnt >= field_ref_counts.get(fk, 1) and fk not in consumed_fields:
                rejected_struct_fields.add(fk)

    return candidates, consumed_fields, rejected_struct_fields


def _has_unconsumed_text(
    field_texts: dict[str, str],
    candidates: dict[str, dict[str, Any]],
    consumed_fields: set[str],
    rejected_struct_fields: set[str],
    branch: CompiledBranch,
    binding: dict[str, Any] | None,
    route_attr_hints: list[str],
) -> bool:
    """Return True if meaningful unconsumed descriptive or labeled text remains for 9B extraction."""
    contracts = (binding or {}).get("fieldContracts") or {}
    desc_fields = set(contracts.get("descriptiveTextFields") or [])
    skip_fields = set(consumed_fields) | set(rejected_struct_fields) | set(route_attr_hints)
    nested_parents = set(contracts.get("nestedMapFields") or []) | set(contracts.get("labeledTextFields") or [])

    explained_tokens: list[str] = []
    for code, cand in candidates.items():
        val_str = cand["value"] if isinstance(cand.get("value"), str) else ""
        span_str = cand["span"] if isinstance(cand.get("span"), str) else ""
        if val_str:
            explained_tokens.append(val_str)
        attr = branch.effective_attrs_by_code.get(code)
        pcfg = (attr.get("parseConfig") or {}) if attr else {}
        # Include raw span tokens when bilingual splitting was applied (e.g. BrandEN/BrandCN) or span wasn't suffix-stripped;
        # avoid erasing stripped trailing category/style suffixes from descriptive text so style slots can still read them!
        if span_str and (
            pcfg.get("preferBilingualChinese")
            or (val_str and normalize_loose(val_str) == normalize_loose(span_str))
        ):
            explained_tokens.append(span_str)
            for part in re.split(r"[\s/|｜,，、;；]+", span_str):
                if len(normalize_loose(part)) >= 2:
                    explained_tokens.append(part)
        if attr and pcfg.get("preferBilingualChinese"):
            for sfx in pcfg.get("stripSuffixes") or []:
                if len(normalize_loose(str(sfx))) >= 2:
                    explained_tokens.append(str(sfx))
    explained_norms = sorted(
        {normalize_loose(t) for t in explained_tokens if len(normalize_loose(t)) >= 2},
        key=lambda s: (-len(s), s),
    )

    for fk, fv in field_texts.items():
        if not fv or fk in skip_fields:
            continue
        if fk in nested_parents and any(k.startswith(f"{fk}.") for k in field_texts):
            continue
        # Skip raw labeled text field if its sibling nested map field already supplied all KV children
        if fk in (contracts.get("labeledTextFields") or []):
            rem_l = normalize_loose(fv)
            for tok in explained_norms:
                if tok and tok in rem_l:
                    rem_l = rem_l.replace(tok, "")
            # Also strip nested key names that were already consumed
            for cf in sorted(consumed_fields, key=lambda s: (-len(s), s)):
                if "." in cf:
                    leaf_k = normalize_loose(cf.rsplit(".", 1)[-1])
                    if leaf_k and leaf_k in rem_l:
                        rem_l = rem_l.replace(leaf_k, "")
            if len(rem_l) < 2:
                continue
        if fk not in desc_fields and "." in fk:
            return True
        rem = normalize_loose(fv)
        for tok in explained_norms:
            if tok and tok in rem:
                rem = rem.replace(tok, "")
        if len(rem) >= 2:
            return True
    return False


def build_v4_text_extract_prompt_and_schema(
    branch: CompiledBranch,
    requested_attrs: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Compile and cache deterministic system prompt and strict JSON schema for 9B pure-text joint extraction."""
    cache_key = tuple(str(a["code"]) for a in requested_attrs)
    cached = branch.prompt_cache.get(cache_key)
    if cached is not None:
        return cached

    slot_lines: list[str] = []
    props: dict[str, Any] = {}
    req_codes: list[str] = []

    for attr in requested_attrs:
        code = str(attr["code"])
        label = nfkc_clean(attr.get("label") or code)
        vtype = str(attr.get("valueType") or "text").strip().lower()
        multi = bool(attr.get("multiValue"))
        desc = nfkc_clean(attr.get("description") or "")
        hint = nfkc_clean(attr.get("extractionHint") or "")

        meta_bits = [f"valueType={vtype}"]
        if multi:
            meta_bits.append("multi=true (output list in `values`)")
        if desc:
            meta_bits.append(f"desc={desc}")
        if hint:
            meta_bits.append(f"rule={hint}")
        slot_lines.append(f"- `{code}` ({label}): " + " | ".join(meta_bits))

        req_codes.append(code)
        if multi:
            props[code] = {
                "type": "object",
                "properties": {
                    "source_field": {"type": "string"},
                    "span": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["source_field", "span", "values"],
                "additionalProperties": False,
            }
        else:
            props[code] = {
                "type": "object",
                "properties": {
                    "source_field": {"type": "string"},
                    "span": {"type": "string"},
                    "value": {"type": ["string", "null"]},
                },
                "required": ["source_field", "span", "value"],
                "additionalProperties": False,
            }

    sys_prompt = (
        "You are a precision e-commerce structured text attribute extraction engine.\n"
        "Extract ONLY attributes explicitly supported by ANY provided listing field (including `[title]`, `[sku_name]`, or nested fields) describing the PRIMARY offered product.\n"
        "STRICT RULES:\n"
        "1. Every requested slot key MUST appear in the returned JSON object.\n"
        "2. For every non-null extracted value, you MUST provide `source_field` (exact field name inside square brackets from the listing, without brackets) "
        "and `span` (exact verbatim substring copied from THAT field).\n"
        "3. If a slot is NOT mentioned or only has a null/unknown placeholder, output `{\"source_field\": \"\", \"span\": \"\", \"value\": null}` "
        "(or `\"values\": []` for multi=true).\n"
        "4. NEVER guess, infer from brand/model alone, invent missing units, or stitch quotes across different fields.\n"
        "5. Ignore gift/packaging/bonus/compatibility clauses that do not describe the primary offered product.\n"
        "6. When a structured field gives a coarse term while the title/description gives a more specific grade, purity, process, inlay, or subtype, extract the MORE SPECIFIC verbatim term and cite its exact `source_field` and `span`.\n"
        "7. Keep exact original units for measurements (NEVER invent a unit for a bare number!) and preserve ALL contiguous and space-separated valid code segments for `valueType=identifier` (NEVER truncate trailing code segments, and NEVER copy brand/series/style names or name+size phrases into identifier slots).\n"
        "8. For specific-granularity spec slots, preserve ALL modifiers/qualifiers/settings verbatim without generalizing to a hypernym. For coarse-granularity slots whose `rule=` lists standard classes, output the exact matching standard class name while citing the exact verbatim `span` from the listing.\n\n"
        "Target attribute slots:\n"
        + "\n".join(slot_lines)
        + "\n\nReturn strict JSON matching the schema with no extra keys or text."
    )

    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "v4_text_joint_extraction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": props,
                "required": req_codes,
                "additionalProperties": False,
            },
        },
    }
    branch.prompt_cache[cache_key] = (sys_prompt, schema)
    return sys_prompt, schema


def _value_consistent_with_span(
    val: str,
    span: str,
    attr: dict[str, Any],
    compiled: CompiledV4Profile,
    *,
    is_numeric_or_pattern: bool = False,
    branch_cat: str = "",
    brand_cid: str | None = None,
) -> bool:
    """Verify `value` is faithfully derived from `span` via direct match, declared rules, or public lexicon."""
    pcfg = attr.get("parseConfig") or {}
    code = str(attr["code"])
    vtype = str(attr.get("valueType") or "text").strip().lower()
    measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
    fold_fn = _fold_fn_for(compiled)
    val_f = fold_fn(val) if fold_fn is not None else val
    span_f = fold_fn(span) if fold_fn is not None else span

    if is_numeric_or_pattern:
        # Strict numeric unit provenance: never allow 9B to fabricate units for unitless bare numbers!
        if measure_kind in ("scalar", "multi_axis") or vtype == "numeric":
            if pcfg.get("requireUnit", True) and not text_has_declared_unit(span_f, pcfg):
                return False
            # Ensure the numbers parsed from span exist (prevents citing an unrelated span)
            span_digits = re.findall(r"\d+(?:\.\d+)?", nfkc_clean(span_f))
            if not span_digits:
                return False
            return True
        # Pattern & identifier slots must actually appear in span (or map via valueMap)
        loose_val = normalize_loose(val_f)
        loose_span = normalize_loose(span_f)
        if not loose_val or not loose_span:
            return False
        if loose_val in loose_span or loose_span in loose_val:
            return True
        val_map = pcfg.get("valueMap") or {}
        if isinstance(val_map, dict):
            norm_val_k = normalize_alias_key(val_f)
            for mk, mv in val_map.items():
                if normalize_alias_key(str(mv)) == norm_val_k and normalize_loose(str(mk)) in loose_span:
                    return True
        return False

    loose_val = normalize_loose(val_f)
    loose_span = normalize_loose(span_f)
    if not loose_val or not loose_span:
        return False

    granularity = str((attr.get("groupingConfig") or {}).get("granularity") or "").strip().lower()
    canon_coarse = bool(pcfg.get("canonicalizeToCoarse"))

    # For specific/composite granularity slots, prevent hallucinating extra specificity not present in `span`
    # (e.g. turning a 1-char coarse span into a longer specific subtype not in `span`).
    if granularity in ("specific", "composite"):
        if loose_val in loose_span:
            return True
    else:
        if loose_val in loose_span or loose_span in loose_val:
            return True

    # Check public lexicon concept equivalence (allows canonical label backed by synonym/descriptive span)
    if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
        lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
        hv = compiled.lexicon.resolve_phrase(code, val_f, category=branch_cat or None, brand_concept_id=brand_cid, policy=lex_pol)
        hs = compiled.lexicon.resolve_phrase(code, span_f, category=branch_cat or None, brand_concept_id=brand_cid, policy=lex_pol)
        if hv.matched and hs.matched and hv.concept_id and hs.concept_id:
            if hv.concept_id == hs.concept_id:
                return True
            if canon_coarse:
                return True
        elif canon_coarse and hs.matched:
            return True
        if hv.matched and hv.concept_id:
            ent = compiled.lexicon.concepts.get(hv.concept_id)
            if ent is not None:
                for surf in ent.surfaces:
                    ns = normalize_loose(fold_fn(surf) if fold_fn is not None else surf)
                    if ns and len(ns) >= 2 and ns in loose_span:
                        return True
    # Check declared valueMap
    val_map = pcfg.get("valueMap") or {}
    if isinstance(val_map, dict):
        norm_val_k = normalize_alias_key(val)
        for mk, mv in val_map.items():
            if normalize_alias_key(str(mv)) == norm_val_k and normalize_loose(str(mk)) in loose_span:
                return True
    # Check negative evidence tokens
    allowed_neg = {normalize_alias_key(str(x)) for x in (pcfg.get("allowNegativeValues") or []) if str(x).strip()}
    if normalize_alias_key(val) in allowed_neg:
        for nt in pcfg.get("negativeEvidenceTokens") or []:
            if normalize_loose(str(nt)) in loose_span:
                return True
    # Check narrativeTermRules / titleCueRules (allows cleaned canonical atomic terms backed by narrative span)
    for rkey in ("narrativeTermRules", "titleCueRules"):
        nrules = pcfg.get(rkey) or []
        if nrules:
            extracted_from_span = extract_narrative_terms_from_text(span, nrules)
            if any(normalize_alias_key(x) == normalize_alias_key(val) for x in extracted_from_span):
                return True
    # Check approved vocabulary equivalence for this attribute
    vocab_bucket = compiled.vocab_by_attr_scope.get((str(attr["code"]), "")) or {}
    if vocab_bucket:
        v_ent = vocab_bucket.get(normalize_alias_key(val))
        s_ent = vocab_bucket.get(normalize_alias_key(span))
        if v_ent is not None and s_ent is not None and v_ent.group_code == s_ent.group_code:
            return True
        if canon_coarse and s_ent is not None:
            # Span itself is a valid approved vocab term; post-pass will canonicalize from span
            return True
        # Also allow when any alias belonging to v_ent's group appears inside span
        if v_ent is not None:
            for norm_a, ent in vocab_bucket.items():
                if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_span:
                    return True
    # Check coarseCategoryRules mapping (e.g. purity span -> coarse category value, or subtype -> standard class)
    derived = derive_coarse_category(span, pcfg)
    if derived:
        if normalize_alias_key(derived) == normalize_alias_key(val):
            return True
        if canon_coarse:
            # Span itself deterministically maps to a declared coarse class; post-pass will canonicalize from span
            return True
    # Disallow fuzzy char-overlap fallback on coarse/enum or strict specific attributes
    if canon_coarse or granularity in ("specific", "composite"):
        return False
    # Allow token overlap >= 60% when value is concise normalized wording of span
    val_chars = set(loose_val)
    span_chars = set(loose_span)
    if val_chars and (len(val_chars & span_chars) / len(val_chars)) >= 0.6:
        return True
    return False


def _extend_unbroken_identifier_in_field(
    code_val: str,
    field_text: str,
    parse_cfg: dict[str, Any] | None = None,
    *,
    compiled: CompiledV4Profile | None = None,
    branch_cat: str = "",
) -> str:
    """Restore truncated mid-token segments (and optional space-separated trailing code segments) from `field_text`."""
    if not code_val or not field_text:
        return code_val
    clean_ft = nfkc_clean(field_text)
    out = code_val
    if " " not in out:
        m = re.search(rf"(?<![A-Za-z0-9]){re.escape(out)}((?:[-_./][A-Za-z0-9]+)+)(?![A-Za-z0-9])", clean_ft, flags=re.IGNORECASE)
        if m:
            out = f"{out}{m.group(1)}"

    pcfg = parse_cfg or {}
    if pcfg.get("extendSpaceCodeSegments"):
        seg_pat = str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,6}$")
        req_digit = bool(pcfg.get("spaceSegmentRequireDigit", True))
        req_upper = bool(pcfg.get("spaceSegmentRequireUppercase", False))
        max_extra = int(pcfg.get("spaceSegmentMaxExtra") or 2)
        reject_pats = [str(p) for p in (pcfg.get("spaceSegmentRejectPatterns") or []) if str(p).strip()]
        reject_words = {str(w).strip().casefold() for w in (pcfg.get("spaceSegmentRejectWords") or []) if str(w).strip()}
        trailing_toks = {str(t).strip().casefold() for t in (pcfg.get("stripTrailingTokens") or []) if str(t).strip()}
        rej_lex_keys: frozenset[str] = frozenset()
        rej_lex_attrs = pcfg.get("spaceSegmentRejectLexiconAttrs") or []
        if rej_lex_attrs and compiled is not None and compiled.lexicon is not None:
            rej_lex_keys = compiled.lexicon.attr_norm_keys(rej_lex_attrs)

        # Locate `out` in `clean_ft` and inspect immediately following space-separated tokens
        m_pos = re.search(rf"(?<![A-Za-z0-9]){re.escape(out)}(?![A-Za-z0-9])", clean_ft, flags=re.IGNORECASE)
        if m_pos:
            tail = clean_ft[m_pos.end():]
            added = 0
            cur_tail = tail
            while added < max_extra:
                m_next = re.match(r"^\s+([A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*)(?=$|\s|[^A-Za-z0-9\-_./])", cur_tail)
                if not m_next:
                    break
                tok = m_next.group(1)
                after_tok = cur_tail[m_next.end():]
                # Skip if followed immediately by decimal/dimension/unit punctuation or lowercase alpha
                if after_tok and after_tok[0] in ".*×x/":
                    break
                if tok.casefold() in trailing_toks or tok.casefold() in reject_words:
                    break
                if req_upper and any(ch.islower() for ch in tok):
                    break
                if not re.fullmatch(seg_pat, tok):
                    break
                if req_digit and not re.search(r"\d", tok):
                    break
                if any(re.search(rp, tok, flags=re.IGNORECASE) for rp in reject_pats):
                    break
                if rej_lex_keys and compiled is not None and compiled.lexicon is not None:
                    if compiled.lexicon.normalize(tok) in rej_lex_keys:
                        break
                out = f"{out} {tok}"
                cur_tail = after_tok
                added += 1
    return out


def _extend_attached_modifier_in_field(
    val_str: str,
    span_str: str,
    field_text: str,
    parse_cfg: dict[str, Any],
) -> tuple[str, str]:
    """If a text-extracted spec value is immediately followed in `field_text` by a declared attached modifier, include it."""
    mods = [str(m).strip() for m in (parse_cfg.get("extendAttachedModifiers") or []) if str(m).strip()]
    if not mods or not val_str or not span_str or not field_text:
        return val_str, span_str
    clean_ft = nfkc_clean(field_text)
    stop_follows = [str(sf).strip() for sf in (parse_cfg.get("extendStopFollows") or []) if str(sf).strip()]
    cur_val = val_str
    cur_span = span_str
    for mod in sorted(mods, key=len, reverse=True):
        if mod.casefold() in cur_val.casefold():
            continue
        pat = re.escape(cur_span) + re.escape(mod)
        m = re.search(pat, clean_ft, flags=re.IGNORECASE)
        if not m:
            continue
        after = clean_ft[m.end():].lstrip()
        if stop_follows and any(after.startswith(sf) for sf in stop_follows):
            continue
        cur_span = clean_ft[m.start():m.end()]
        if cur_val.casefold() == span_str.casefold():
            cur_val = f"{cur_val}{mod}"
        else:
            cur_val = f"{cur_val}{mod}"
        break
    return cur_val, cur_span


async def extract_branch_attributes_v4(
    *,
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    record: dict[str, Any],
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    binding: dict[str, Any] | None,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore | None = None,
    call_tracker: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Run V4 structured direct read + optional single 9B pure-text joint extraction + CPU audit."""
    if branch.terminal or not branch.effective_attrs:
        return {
            "attributes": {},
            "calls9bText": 0,
            "textSkipped": True,
            "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "trace": {"terminal": branch.terminal, "structuredLocked": [], "requested9bSlots": []},
        }

    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    candidates, consumed_fields, rejected_struct_fields = _extract_structured_candidates(
        compiled, branch, raw_item, field_texts, nested_kv, binding
    )

    locked_codes = [c for c, v in candidates.items() if v.get("locked")]
    pending_attrs = [
        attr for attr in branch.effective_attrs
        if str(attr["code"]) not in set(locked_codes)
    ]

    route_hints = [str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h)]
    unconsumed = bool(pending_attrs) and _has_unconsumed_text(
        field_texts, candidates, consumed_fields, rejected_struct_fields, branch, binding, route_hints
    )

    span_stats: dict[str, Any] = {
        "checked": 0,
        "directHit": 0,
        "fallbackHit": 0,
        "rejected": 0,
        "byAttr": {},
    }

    def _bump_span(attr_code: str, outcome: str) -> None:
        span_stats["checked"] += 1
        span_stats[outcome] += 1
        b = span_stats["byAttr"].setdefault(attr_code, {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0})
        b["checked"] += 1
        b[outcome] += 1

    llm_slots: dict[str, Any] = {}
    calls_9b_text = 0
    llm_trace: dict[str, Any] | None = None

    if pending_attrs and unconsumed:
        sys_prompt, schema = build_v4_text_extract_prompt_and_schema(branch, pending_attrs)
        prompt_fields = {k: v for k, v in field_texts.items() if k not in rejected_struct_fields}
        listing_str = format_listing_for_prompt(prompt_fields)
        user_msg = f"Product listing:\n{listing_str}"

        async def _invoke_9b() -> Any:
            if call_tracker is not None:
                call_tracker["calls9bText"] = int(call_tracker.get("calls9bText", 0)) + 1
            return await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=user_msg,
                tier="default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=1536,
                response_format=schema,
                temperature_override=0.0,
                strict_mode=True,
                required_json_keys=[str(a["code"]) for a in pending_attrs],
            )

        if sem_primary is not None:
            async with sem_primary:
                res = await _invoke_9b()
        else:
            res = await _invoke_9b()

        calls_9b_text = 1
        llm_slots = res.parsedJson
        llm_trace = {
            "model": res.model,
            "latencyMs": res.latencyMs,
            "usage": res.usage,
            "requestedSlots": [str(a["code"]) for a in pending_attrs],
        }

    # Audit & merge structured candidates + 9B extracted slots
    branch_cat = branch.route_canonical_name
    fold_fn = _fold_fn_for(compiled)
    contracts = (binding or {}).get("fieldContracts") or {}
    desc_fields_ordered = list(
        dict.fromkeys(str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f))
    )
    desc_fields = set(desc_fields_ordered)
    labeled_fields = {str(f) for f in (contracts.get("labeledTextFields") or []) if str(f)}
    text_ctx_fields = desc_fields | labeled_fields
    all_listing_text = " ".join(field_texts.values())
    brand_cid_prelim = _resolve_brand_concept_id(compiled, branch_cat, candidates)

    final_attrs: dict[str, dict[str, Any]] = {}
    audit_warnings: list[dict[str, Any]] = []

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        multi = bool(attr.get("multiValue"))
        vtype = str(attr.get("valueType") or "text").strip().lower()
        measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
        is_num_or_pat = (measure_kind in ("scalar", "multi_axis", "pattern")) or (vtype in ("numeric", "identifier"))

        cand = candidates.get(code)
        if cand is not None and cand.get("status") == "unverifiable":
            final_attrs[code] = _make_unverifiable_slot(
                code,
                label=str(cand.get("unverifiableLabel") or "无法判定"),
                reason=str(cand.get("abstainReason") or "structured_unverifiable"),
                source_field=str(cand.get("sourceField") or ""),
                span=str(cand.get("span") or ""),
            )
            continue
        if cand is not None and cand.get("locked"):
            final_attrs[code] = {
                "code": code,
                "status": "ok",
                "rawValue": cand["rawValue"],
                "value": cand["value"],
                "values": cand["values"],
                "parsedValue": cand.get("parsedValue"),
                "source": "structured",
                "sourceField": cand.get("sourceField") or "",
                "span": cand.get("span") or "",
            }
            continue

        entry = llm_slots.get(code) if isinstance(llm_slots, dict) else None
        text_accepted: dict[str, Any] | None = None
        text_unverifiable: dict[str, Any] | None = None

        if isinstance(entry, dict):
            src_field = nfkc_clean(entry.get("source_field") or "").strip("[] ")
            span = nfkc_clean(entry.get("span") or "")
            if multi:
                raw_vals = entry.get("values") if isinstance(entry.get("values"), list) else []
                parsed_multi = _parse_slot_value(
                    attr,
                    raw_vals,
                    compiled,
                    branch_cat=branch_cat,
                    brand_cid=brand_cid_prelim,
                    span=span,
                    source_field=src_field,
                )
                if parsed_multi["status"] == "ok" and parsed_multi["values"]:
                    grounded, matched_field, fb_used, g_reason = verify_span_in_fields(
                        span, src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                    )
                    if grounded:
                        _bump_span(code, "fallbackHit" if fb_used else "directHit")
                        field_body = field_texts.get(matched_field or "", "")
                        grounded_vals: list[str] = []
                        for item_v in parsed_multi["values"]:
                            ok_item, _, _, _ = verify_span_in_fields(
                                item_v, matched_field or "", {matched_field or "": field_body}, allow_fallback=False, fold_fn=fold_fn
                            )
                            if ok_item or _value_consistent_with_span(
                                item_v, span, attr, compiled, branch_cat=branch_cat, brand_cid=brand_cid_prelim
                            ):
                                grounded_vals.append(item_v)
                        if grounded_vals:
                            text_accepted = {
                                "code": code,
                                "status": "ok",
                                "rawValue": raw_vals,
                                "value": grounded_vals,
                                "values": grounded_vals,
                                "parsedValue": grounded_vals,
                                "source": "text",
                                "sourceField": matched_field or src_field,
                                "span": span,
                                "spanFallbackField": fb_used,
                            }
                    else:
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": g_reason, "span": span, "sourceField": src_field})
            else:
                raw_val = entry.get("value")
                parsed_single = _parse_slot_value(
                    attr,
                    raw_val,
                    compiled,
                    branch_cat=branch_cat,
                    brand_cid=brand_cid_prelim,
                    span=span,
                    source_field=src_field,
                )
                if parsed_single["status"] == "unverifiable":
                    grounded_u, matched_u, _, _ = verify_span_in_fields(
                        span or str(raw_val or ""), src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                    )
                    if grounded_u:
                        text_unverifiable = _make_unverifiable_slot(
                            code,
                            label=str(parsed_single.get("unverifiableLabel") or "无法判定"),
                            reason=str(parsed_single.get("warning") or "text_unverifiable"),
                            source_field=matched_u or src_field,
                            span=span,
                        )
                elif parsed_single["status"] == "ok" and parsed_single["value"] is not None:
                    grounded, matched_field, fb_used, g_reason = verify_span_in_fields(
                        span, src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                    )
                    if not grounded:
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": g_reason, "span": span, "sourceField": src_field, "value": raw_val})
                    elif not _value_consistent_with_span(
                        str(parsed_single["value"]),
                        span,
                        attr,
                        compiled,
                        is_numeric_or_pattern=is_num_or_pat,
                        branch_cat=branch_cat,
                        brand_cid=brand_cid_prelim,
                    ):
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": "value_inconsistent_with_span", "span": span, "value": parsed_single["value"]})
                    else:
                        # If span itself contains an unverifiable slash range/pattern, mark unverifiable instead of truncating!
                        if is_num_or_pat and span:
                            span_chk = _parse_slot_value(
                                attr, span, compiled, branch_cat=branch_cat, span=span, source_field=matched_field or src_field
                            )
                            if span_chk["status"] == "unverifiable":
                                text_unverifiable = _make_unverifiable_slot(
                                    code,
                                    label=str(span_chk.get("unverifiableLabel") or "无法判定"),
                                    reason=str(span_chk.get("warning") or "span_unverifiable"),
                                    source_field=matched_field or src_field,
                                    span=span,
                                )
                        if text_unverifiable is None:
                            _bump_span(code, "fallbackHit" if fb_used else "directHit")
                            final_single_val = parsed_single["value"]
                            final_single_vals = parsed_single["values"]
                            final_single_parsed = parsed_single.get("parsedValue")
                            if vtype == "identifier" and pcfg.get("extendUnbrokenTokenInField") and isinstance(final_single_val, str):
                                extended = _extend_unbroken_identifier_in_field(
                                    final_single_val,
                                    field_texts.get(matched_field or src_field, ""),
                                    pcfg,
                                    compiled=compiled,
                                    branch_cat=branch_cat,
                                )
                                if extended != final_single_val:
                                    re_ext = parse_identifier_value(extended, pcfg, from_structured=False)
                                    if re_ext["status"] == "ok" and re_ext.get("value"):
                                        final_single_val = re_ext["value"]
                                        final_single_vals = [re_ext["value"]]
                                        final_single_parsed = re_ext.get("parsedValue")
                            final_span = span
                            if pcfg.get("extendAttachedModifiers") and isinstance(final_single_val, str):
                                ext_v, ext_s = _extend_attached_modifier_in_field(
                                    final_single_val,
                                    final_span,
                                    field_texts.get(matched_field or src_field, ""),
                                    pcfg,
                                )
                                if ext_v != final_single_val:
                                    final_single_val = ext_v
                                    final_single_vals = [ext_v]
                                    final_single_parsed = ext_v
                                    final_span = ext_s
                            text_accepted = {
                                "code": code,
                                "status": "ok",
                                "rawValue": raw_val,
                                "value": final_single_val,
                                "values": final_single_vals,
                                "parsedValue": final_single_parsed,
                                "source": "text",
                                "sourceField": matched_field or src_field,
                                "span": final_span,
                                "spanFallbackField": fb_used,
                            }
                elif parsed_single["status"] == "missing" and raw_val is not None and nfkc_clean(raw_val) != "":
                    if is_num_or_pat and span:
                        grounded, matched_field, fb_used, _ = verify_span_in_fields(
                            span, src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                        )
                        if grounded:
                            re_span = _parse_slot_value(
                                attr, span, compiled, branch_cat=branch_cat, span=span, source_field=matched_field or src_field
                            )
                            if re_span["status"] == "unverifiable":
                                text_unverifiable = _make_unverifiable_slot(
                                    code,
                                    label=str(re_span.get("unverifiableLabel") or "无法判定"),
                                    reason=str(re_span.get("warning") or "span_unverifiable"),
                                    source_field=matched_field or src_field,
                                    span=span,
                                )
                            elif re_span["status"] == "ok" and re_span["value"] is not None:
                                _bump_span(code, "fallbackHit" if fb_used else "directHit")
                                text_accepted = {
                                    "code": code,
                                    "status": "ok",
                                    "rawValue": span,
                                    "value": re_span["value"],
                                    "values": re_span["values"],
                                    "parsedValue": re_span.get("parsedValue"),
                                    "source": "text",
                                    "sourceField": matched_field or src_field,
                                    "span": span,
                                    "spanFallbackField": fb_used,
                                }
                            else:
                                audit_warnings.append({"attr": code, "reason": parsed_single.get("warning"), "value": raw_val, "span": span})
                        else:
                            _bump_span(code, "rejected")
                            audit_warnings.append({"attr": code, "reason": "ungrounded_and_invalid", "value": raw_val, "span": span})
                    else:
                        audit_warnings.append({"attr": code, "reason": parsed_single.get("warning"), "value": raw_val})

        # Merge structured candidate with text extraction result
        if text_unverifiable is not None and cand is None:
            final_attrs[code] = text_unverifiable
        elif cand is not None and text_accepted is not None:
            if multi:
                merged_vals: list[str] = []
                seen_mv: set[str] = set()
                for mv in [*(cand.get("values") or []), *(text_accepted.get("values") or [])]:
                    mk = normalize_alias_key(str(mv), strip_punctuation=True)
                    if mk and mk not in seen_mv:
                        seen_mv.add(mk)
                        merged_vals.append(str(mv))
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": cand["rawValue"],
                    "value": merged_vals,
                    "values": merged_vals,
                    "parsedValue": merged_vals,
                    "source": "structured+text",
                    "sourceField": cand.get("sourceField") or text_accepted.get("sourceField") or "",
                    "span": cand.get("span") or text_accepted.get("span") or "",
                }
            else:
                s_val = str(cand["value"])
                t_val = str(text_accepted["value"])
                # Guard against hallucinated refinement citing the exact same structured field/span with no new text evidence
                same_unrefined_span = (
                    str(text_accepted.get("sourceField") or "") == str(cand.get("sourceField") or "")
                    and normalize_loose(str(text_accepted.get("span") or "")) == normalize_loose(s_val)
                    and normalize_loose(t_val) != normalize_loose(s_val)
                )
                sec_struct_set = {
                    normalize_alias_key(str(x))
                    for x in (pcfg.get("secondaryStructuredValues") or [])
                    if str(x).strip()
                }
                t_is_secondary = bool(sec_struct_set and normalize_alias_key(t_val) in sec_struct_set)
                if (
                    cand.get("isSecondaryStructured")
                    and not same_unrefined_span
                    and str(text_accepted.get("sourceField") or "") != str(cand.get("sourceField") or "")
                    and not t_is_secondary
                ):
                    rel = "refines"
                else:
                    rel = (
                        "conflict"
                        if same_unrefined_span
                        else _check_refinement_with_lexicon(
                            compiled, branch_cat, code, s_val, t_val, pcfg, brand_cid=brand_cid_prelim
                        )
                    )
                if rel == "refines":
                    text_accepted["refinedFromStructured"] = s_val
                    final_attrs[code] = text_accepted
                elif rel == "same":
                    final_attrs[code] = {
                        "code": code,
                        "status": "ok",
                        "rawValue": cand["rawValue"],
                        "value": cand["value"],
                        "values": cand["values"],
                        "parsedValue": cand.get("parsedValue"),
                        "source": "structured",
                        "sourceField": cand.get("sourceField") or "",
                        "span": cand.get("span") or "",
                    }
                elif (
                    pcfg.get("conflictMarksUnverifiable")
                    and not same_unrefined_span
                    and str(text_accepted.get("sourceField") or "") != str(cand.get("sourceField") or "")
                ):
                    audit_warnings.append(
                        {
                            "attr": code,
                            "reason": "structured_text_conflict_unverifiable",
                            "structuredValue": s_val,
                            "textValue": t_val,
                        }
                    )
                    final_attrs[code] = _make_unverifiable_slot(
                        code,
                        label=str(pcfg.get("unverifiableLabel") or "无法判定"),
                        reason="structured_text_conflict",
                        conflicting=[s_val, t_val],
                        source_field=str(text_accepted.get("sourceField") or ""),
                        span=str(text_accepted.get("span") or ""),
                    )
                else:
                    audit_warnings.append(
                        {
                            "attr": code,
                            "reason": "structured_text_conflict_kept_structured",
                            "structuredValue": s_val,
                            "textValue": t_val,
                        }
                    )
                    final_attrs[code] = {
                        "code": code,
                        "status": "ok",
                        "rawValue": cand["rawValue"],
                        "value": cand["value"],
                        "values": cand["values"],
                        "parsedValue": cand.get("parsedValue"),
                        "source": "structured",
                        "sourceField": cand.get("sourceField") or "",
                        "span": cand.get("span") or "",
                        "conflictingTextValue": t_val,
                    }
        elif text_accepted is not None:
            final_attrs[code] = text_accepted
        elif cand is not None:
            final_attrs[code] = {
                "code": code,
                "status": "ok",
                "rawValue": cand["rawValue"],
                "value": cand["value"],
                "values": cand["values"],
                "parsedValue": cand.get("parsedValue"),
                "source": "structured",
                "sourceField": cand.get("sourceField") or "",
                "span": cand.get("span") or "",
                **({"isSecondaryStructured": True} if cand.get("isSecondaryStructured") else {}),
            }
        else:
            final_attrs[code] = _make_missing_slot(code)

        # Deterministic multi-value cue & full-field public-lexicon scanning (R8.2)
        if multi:
            extra_hits: list[str] = []
            extra_field = ""
            extra_span = ""

            if pcfg.get("titleCueRules") and pcfg.get("cueExtractFromFields"):
                for cf in pcfg.get("cueExtractFromFields") or []:
                    ftxt = field_texts.get(str(cf), "")
                    if not ftxt:
                        continue
                    folded_ft = fold_fn(ftxt) if fold_fn is not None else ftxt
                    found_cues = extract_narrative_terms_from_text(folded_ft, pcfg["titleCueRules"])
                    if found_cues:
                        if not extra_field:
                            extra_field = str(cf)
                            extra_span = ftxt
                        for fc in found_cues:
                            if fc not in extra_hits:
                                extra_hits.append(fc)

            # Full-field public lexicon scan (supports wildcard field prefixes like "raw_specs.*")
            if compiled.lexicon is not None and pcfg.get("lexiconScanFields"):
                lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
                excl_key_res = [re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("lexiconScanExcludeKeyPatterns") or []) if str(p).strip()]
                scan_mask_res = [re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("lexiconScanMaskRegexes") or []) if str(p).strip()]
                labeled_set = set(contracts.get("labeledTextFields") or [])
                has_nested_children = any("." in k for k in field_texts.keys())
                matched_fks: list[str] = []
                for spec in pcfg.get("lexiconScanFields") or []:
                    s_spec = str(spec).strip()
                    if not s_spec:
                        continue
                    if s_spec.endswith(".*"):
                        pref = s_spec[:-1]
                        matched_fks.extend(k for k in field_texts.keys() if k.startswith(pref))
                    elif s_spec in field_texts:
                        matched_fks.append(s_spec)
                seen_fks: set[str] = set()
                for fk in matched_fks:
                    if fk in seen_fks:
                        continue
                    seen_fks.add(fk)
                    if fk in labeled_set and has_nested_children and pcfg.get("skipLabeledTextScanWhenNestedPresent", True):
                        continue
                    leaf_k = fk.rsplit(".", 1)[-1] if "." in fk else fk
                    folded_lk = fold_fn(leaf_k) if fold_fn is not None else leaf_k
                    if excl_key_res and any(rx.search(folded_lk) for rx in excl_key_res):
                        continue
                    ftxt = field_texts.get(fk, "")
                    if not ftxt:
                        continue
                    scan_txt = fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt)
                    for mrx in scan_mask_res:
                        scan_txt = mrx.sub(lambda m: " " * len(m.group(0)), scan_txt)
                    if not scan_txt.strip():
                        continue
                    for lhit in compiled.lexicon.scan_multi_concepts(code, scan_txt, category=branch_cat, policy=lex_pol):
                        if lhit.canonical_label and lhit.canonical_label not in extra_hits:
                            if not extra_field:
                                extra_field = fk
                                extra_span = lhit.matched_surface or ftxt
                            extra_hits.append(lhit.canonical_label)

            # Declarative KV trigger rules (e.g. specific spec key + value -> multi-value concept)
            kv_rules = pcfg.get("fieldKvTriggerRules") or []
            if kv_rules:
                kv_pairs: list[tuple[str, str, str]] = []
                for fk, fv in field_texts.items():
                    if "." in fk and fv:
                        kv_pairs.append((fk, fk.rsplit(".", 1)[-1], fv))
                for nk, nv in nested_kv.items():
                    if nv:
                        kv_pairs.append((nk, nk, nv))
                for fk, leaf_k, fv in kv_pairs:
                    folded_k = fold_fn(leaf_k) if fold_fn is not None else leaf_k
                    folded_v = fold_fn(fv) if fold_fn is not None else fv
                    for rule in kv_rules:
                        if not isinstance(rule, dict):
                            continue
                        kpat = str(rule.get("keyPattern") or "").strip()
                        vpat = str(rule.get("valuePattern") or "").strip()
                        canon = str(rule.get("canonical") or "").strip()
                        if not canon or not vpat:
                            continue
                        if kpat and not re.search(kpat, folded_k, flags=re.IGNORECASE):
                            continue
                        if re.search(vpat, folded_v, flags=re.IGNORECASE):
                            excl_v = str(rule.get("excludeValuePattern") or "").strip()
                            if excl_v and re.search(excl_v, folded_v, flags=re.IGNORECASE):
                                continue
                            if canon not in extra_hits:
                                if not extra_field:
                                    extra_field = fk
                                    extra_span = fv
                                extra_hits.append(canon)

            if extra_hits:
                cur = final_attrs[code]
                existing = list(cur.get("values") or []) if cur.get("status") == "ok" else []
                merged_cues: list[str] = []
                seen_ck: set[str] = set()
                for mv in [*existing, *extra_hits]:
                    ck = normalize_alias_key(str(mv), strip_punctuation=True)
                    if ck and ck not in seen_ck:
                        seen_ck.add(ck)
                        merged_cues.append(str(mv))
                if merged_cues:
                    if cur.get("status") == "ok":
                        cur["value"] = merged_cues
                        cur["values"] = merged_cues
                        cur["parsedValue"] = merged_cues
                    else:
                        final_attrs[code] = {
                            "code": code,
                            "status": "ok",
                            "rawValue": extra_hits,
                            "value": merged_cues,
                            "values": merged_cues,
                            "parsedValue": merged_cues,
                            "source": "text",
                            "sourceField": extra_field,
                            "span": extra_span,
                        }

    # Resolve brand against public lexicon FIRST so downstream series R6.3/R6.4 scoping has exact brand_concept_id
    if "brand" in final_attrs and "brand" in branch.effective_attrs_by_code:
        final_attrs["brand"] = _normalize_slot_with_lexicon(
            compiled, branch_cat, branch.effective_attrs_by_code["brand"], final_attrs["brand"]
        )
    brand_cid = _resolve_brand_concept_id(compiled, branch_cat, final_attrs)

    # Post-pass 1: strip parent attribute prefix (R6.3 CJK + Latin via public lexicon brand aliases)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if not pcfg.get("stripParentAttrPrefix"):
            continue
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok" or not isinstance(slot.get("value"), str):
            continue
        parent_vals: list[str] = []
        for sc in attr.get("scopeAttrCodes") or []:
            sc_code = str(sc)
            ps = final_attrs.get(sc_code)
            if ps and ps.get("status") == "ok" and isinstance(ps.get("value"), str):
                parent_vals.append(ps["value"])
                if ps.get("span"):
                    parent_vals.append(str(ps["span"]))
                p_vocab = compiled.vocab_by_attr_scope.get((sc_code, "")) or {}
                p_ent = p_vocab.get(normalize_alias_key(ps["value"]))
                if p_ent is not None:
                    for ent in p_vocab.values():
                        if ent.group_code == p_ent.group_code and ent.raw_alias:
                            parent_vals.append(ent.raw_alias)
            if sc_code == "brand" and brand_cid and compiled.lexicon is not None:
                parent_vals.extend(compiled.lexicon.brand_surfaces_for(brand_cid))
        if parent_vals:
            protected_norms: frozenset[str] = frozenset()
            extra_suffixes: tuple[str, ...] | None = None
            if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
                cur_val = slot["value"]
                folded_v = fold_fn(cur_val) if fold_fn is not None else cur_val
                if compiled.lexicon.lookup(code, folded_v, category=branch_cat, brand_concept_id=brand_cid).matched:
                    protected_norms = frozenset({normalize_alias_key(folded_v), normalize_alias_key(cur_val)})
                sfx_attrs = pcfg.get("stripLexiconSuffixAttrs") or []
                if sfx_attrs:
                    extra_suffixes = compiled.lexicon.attr_raw_surfaces(sfx_attrs)
            re_clean = apply_text_cleaners(
                slot["value"],
                pcfg,
                parent_values=parent_vals,
                span=slot.get("span", ""),
                source_field=str(slot.get("sourceField") or ""),
                unknown_sentinels=compiled.unknown_sentinels,
                protected_norms=protected_norms,
                extra_strip_suffixes=extra_suffixes,
                fold_fn=fold_fn,
            )
            if re_clean["status"] == "ok" and re_clean.get("value") and not is_unknown_value(
                re_clean["value"],
                unknown_sentinels=compiled.unknown_sentinels,
                default_negative_sentinels=compiled.default_negative_sentinels,
                attr_parse_cfg=pcfg,
            ):
                slot["value"] = re_clean["value"]
                slot["values"] = [re_clean["value"]]
                if isinstance(slot.get("parsedValue"), str):
                    slot["parsedValue"] = re_clean.get("parsedValue", re_clean["value"])
            else:
                audit_warnings.append({"attr": code, "reason": "invalid_after_parent_prefix_strip", "value": slot["value"]})
                final_attrs[code] = _make_missing_slot(code, reason="invalid_after_parent_prefix_strip")

    # Post-pass 1.5: cross-attribute collision guard (supports both text and structured when rejectMatchesAttrAllSources=true)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok" or not isinstance(slot.get("value"), str):
            continue
        if slot.get("source") != "text" and not pcfg.get("rejectMatchesAttrAllSources"):
            continue
        val_norm = normalize_loose(slot["value"])
        if not val_norm:
            continue
        dropped = False
        for ref_code in pcfg.get("rejectMatchesAttr") or []:
            other = final_attrs.get(str(ref_code))
            if not other or other.get("status") != "ok" or not isinstance(other.get("value"), str):
                continue
            other_norms = {normalize_loose(other["value"])}
            if other.get("span"):
                other_norms.add(normalize_loose(str(other["span"])))
            other_norms.discard("")
            if val_norm in other_norms:
                dropped = True
                break
        if not dropped and pcfg.get("rejectSubstringOfAttr"):
            min_sub_len = int(pcfg.get("rejectSubstringMinLen") or 4)
            if len(val_norm) >= min_sub_len and (slot.get("source") == "text" or pcfg.get("rejectSubstringAllSources")):
                for ref_code in pcfg.get("rejectSubstringOfAttr") or []:
                    other = final_attrs.get(str(ref_code))
                    if not other or other.get("status") != "ok" or not isinstance(other.get("value"), str):
                        continue
                    other_norms = {normalize_loose(other["value"])}
                    if other.get("span"):
                        other_norms.add(normalize_loose(str(other["span"])))
                    if any(on and val_norm in on for on in other_norms):
                        dropped = True
                        break
        if not dropped:
            for ref_code in pcfg.get("rejectAttrPlusShortNum") or []:
                other = final_attrs.get(str(ref_code))
                if not other or other.get("status") != "ok" or not isinstance(other.get("value"), str):
                    continue
                on = normalize_loose(other["value"])
                if len(on) >= 2 and (
                    re.fullmatch(rf"{re.escape(on)}\d{{1,2}}", val_norm)
                    or re.fullmatch(rf"\d{{1,2}}{re.escape(on)}", val_norm)
                ):
                    dropped = True
                    break
        if dropped:
            audit_warnings.append({"attr": code, "reason": "cross_attr_collision_rejected", "value": slot["value"]})
            final_attrs[code] = _make_missing_slot(code, reason="cross_attr_collision_rejected")

    # Pre-pass 1.9: enforce part/local-context and cross-attribute span guards BEFORE derivation & fallback scans
    # so rejected text slots never pollute derived slots and allow fallback scans to recover valid evidence.
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        ok_ctx, ctx_reason = _check_part_and_local_context(
            code, slot, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
        )
        if not ok_ctx:
            audit_warnings.append({"attr": code, "reason": ctx_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=ctx_reason)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        ok_xspan, xspan_reason = _check_cross_attr_span_exclusion(slot, attr, final_attrs, field_texts, fold_fn=fold_fn)
        if not ok_xspan:
            audit_warnings.append({"attr": code, "reason": xspan_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=xspan_reason)
            continue
        ok_scope, scope_reason = _check_scope_attr_span_guard(
            code, slot, attr, compiled, branch, field_texts, final_attrs, binding, brand_cid, fold_fn=fold_fn
        )
        if not ok_scope:
            audit_warnings.append({"attr": code, "reason": scope_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=scope_reason)

    def _run_derivations_and_coarse_canon() -> None:
        folded_all_txt = fold_fn(all_listing_text) if fold_fn is not None else all_listing_text
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            pcfg = attr.get("parseConfig") or {}
            deriv_src = str(pcfg.get("deriveFromAttr") or "").strip()
            deriv_if_missing_src = str(pcfg.get("deriveIfMissingFromAttr") or "").strip()
            coarse_rules = pcfg.get("coarseCategoryRules") or []
            canon_coarse = bool(pcfg.get("canonicalizeToCoarse"))
            if not deriv_src and not deriv_if_missing_src and not coarse_rules and not canon_coarse:
                continue

            cur_slot = final_attrs.get(code)
            if deriv_src:
                src_slot = final_attrs.get(deriv_src)
                if src_slot and src_slot.get("status") == "ok" and isinstance(src_slot.get("value"), str):
                    derived_cat = derive_coarse_category(src_slot["value"], pcfg)
                    if derived_cat:
                        final_attrs[code] = {
                            "code": code,
                            "status": "ok",
                            "rawValue": src_slot["value"],
                            "value": derived_cat,
                            "values": [derived_cat],
                            "parsedValue": {"derivedFrom": deriv_src, "sourceValue": src_slot["value"], "category": derived_cat},
                            "source": "derived",
                            "sourceField": src_slot.get("sourceField") or "",
                            "span": src_slot.get("span") or "",
                        }
                        continue
                elif cur_slot and cur_slot.get("source") == "derived":
                    final_attrs[code] = _make_missing_slot(code, reason="derived_source_cleared")
                    cur_slot = final_attrs[code]

            if deriv_if_missing_src and (not cur_slot or cur_slot.get("status") != "ok"):
                src_slot = final_attrs.get(deriv_if_missing_src)
                if src_slot and src_slot.get("status") == "ok" and isinstance(src_slot.get("value"), str):
                    block_pats = pcfg.get("deriveIfMissingBlockPatterns") or []
                    blocked = any(re.search(str(bp), folded_all_txt, flags=re.IGNORECASE) for bp in block_pats if bp)
                    if not blocked:
                        d_rules = pcfg.get("deriveIfMissingRules") or []
                        derived_fb = derive_coarse_category(src_slot["value"], {"coarseCategoryRules": d_rules})
                        if derived_fb:
                            final_attrs[code] = {
                                "code": code,
                                "status": "ok",
                                "rawValue": src_slot["value"],
                                "value": derived_fb,
                                "values": [derived_fb],
                                "parsedValue": {"derivedFrom": deriv_if_missing_src, "sourceValue": src_slot["value"], "category": derived_fb},
                                "source": "derived",
                                "sourceField": src_slot.get("sourceField") or "",
                                "span": src_slot.get("span") or "",
                            }
                            continue

            if cur_slot and cur_slot.get("status") == "ok" and isinstance(cur_slot.get("value"), str):
                mapped_cat: str | None = None
                span_str = str(cur_slot.get("span") or "").strip()
                if canon_coarse:
                    # Resolve via public lexicon FIRST for BOTH structured and text slots so multi-distinct rules
                    # (e.g. "A/B" -> multicolor) take precedence over first-match coarseCategoryRules!
                    if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
                        lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
                        if span_str and cur_slot.get("source") == "text":
                            span_lex_hit = compiled.lexicon.resolve_phrase(
                                code,
                                fold_fn(span_str) if fold_fn is not None else span_str,
                                category=branch_cat,
                                policy=lex_pol,
                            )
                            if span_lex_hit.matched and span_lex_hit.canonical_label:
                                mapped_cat = span_lex_hit.canonical_label
                        if mapped_cat is None:
                            val_lex_hit = compiled.lexicon.resolve_phrase(
                                code,
                                fold_fn(cur_slot["value"]) if fold_fn is not None else cur_slot["value"],
                                category=branch_cat,
                                policy=lex_pol,
                            )
                            if val_lex_hit.matched and val_lex_hit.canonical_label:
                                mapped_cat = val_lex_hit.canonical_label
                    vocab_bucket = compiled.vocab_by_attr_scope.get((code, "")) or {}
                    v_ent = vocab_bucket.get(normalize_alias_key(cur_slot["value"]))
                    val_canon = v_ent.canonical_name if v_ent is not None else None
                    if mapped_cat is None and span_str and cur_slot.get("source") == "text":
                        s_ent = vocab_bucket.get(normalize_alias_key(span_str))
                        if s_ent is not None:
                            mapped_cat = s_ent.canonical_name
                        else:
                            span_supports_val = False
                            if val_canon:
                                for rule in coarse_rules:
                                    if str(rule.get("category") or "").strip() == val_canon:
                                        if any(re.search(str(pat), span_str, flags=re.IGNORECASE) for pat in (rule.get("patterns") or []) if pat):
                                            span_supports_val = True
                                            break
                                if not span_supports_val and v_ent is not None:
                                    loose_sp = normalize_loose(span_str)
                                    for ent in vocab_bucket.values():
                                        if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_sp:
                                            span_supports_val = True
                                            break
                            if span_supports_val and val_canon:
                                mapped_cat = val_canon
                            elif coarse_rules:
                                mapped_cat = derive_coarse_category(span_str, pcfg)
                    if mapped_cat is None and val_canon is not None:
                        mapped_cat = val_canon
                if mapped_cat is None and coarse_rules:
                    mapped_cat = derive_coarse_category(cur_slot["value"], pcfg)
                if mapped_cat:
                    prev_val = cur_slot.get("value")
                    cur_slot["rawValue"] = cur_slot.get("rawValue") or cur_slot["value"]
                    cur_slot["value"] = mapped_cat
                    cur_slot["values"] = [mapped_cat]
                    cur_slot["parsedValue"] = {"category": mapped_cat, "sourceValue": cur_slot["rawValue"]}
                    if mapped_cat != prev_val:
                        cur_slot.pop("conceptId", None)

    # Post-pass 2: deterministic attribute derivation & coarse-category canonicalization
    _run_derivations_and_coarse_canon()

    def _mask_text_for_scan(txt: str, fb_cfg: dict[str, Any]) -> str:
        masked = fold_fn(nfkc_clean(txt)) if fold_fn is not None else nfkc_clean(txt)
        for p in fb_cfg.get("maskRegexes") or []:
            ps = str(p).strip()
            if ps:
                masked = re.sub(ps, lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
        for mt in sorted([str(m).strip() for m in (fb_cfg.get("maskTerms") or []) if str(m).strip()], key=len, reverse=True):
            mt_f = fold_fn(mt) if fold_fn is not None else mt
            masked = re.sub(re.escape(mt_f), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
        mask_attrs = [str(a).strip() for a in (fb_cfg.get("maskExtractedAttrs") or []) if str(a).strip()]
        if mask_attrs:
            to_mask: list[str] = []
            for ma in mask_attrs:
                mslot = final_attrs.get(ma)
                if not mslot or mslot.get("status") != "ok":
                    continue
                for mv in (mslot.get("span"), mslot.get("value")):
                    if isinstance(mv, str) and len(mv.strip()) >= 2:
                        to_mask.append(fold_fn(nfkc_clean(mv)) if fold_fn is not None else nfkc_clean(mv))
            for tok in sorted(dict.fromkeys(to_mask), key=len, reverse=True):
                if tok.isascii() and tok.replace(" ", "").isalnum():
                    masked = re.sub(rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])", lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
                else:
                    masked = re.sub(re.escape(tok), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
        for mrule in fb_cfg.get("maskAttrSpansWhen") or []:
            if not isinstance(mrule, dict):
                continue
            ma = str(mrule.get("attr") or "").strip()
            mslot = final_attrs.get(ma) if ma else None
            if not mslot or mslot.get("status") != "ok":
                continue
            if mrule.get("onlyWhenNonDerived", True) and mslot.get("source") == "derived":
                continue
            sp_raw = str(mslot.get("span") or "").strip()
            if len(sp_raw) < 2:
                continue
            sp_f = fold_fn(nfkc_clean(sp_raw)) if fold_fn is not None else nfkc_clean(sp_raw)
            excl_sp_pats = [str(p) for p in (mrule.get("excludeSpanPatterns") or []) if str(p).strip()]
            if excl_sp_pats and any(re.search(ep, sp_f, flags=re.IGNORECASE) for ep in excl_sp_pats):
                continue
            req_pats = [str(p) for p in (mrule.get("spanPatterns") or []) if str(p).strip()]
            req_cids = {str(c).strip() for c in (mrule.get("orConceptIds") or []) if str(c).strip()}
            req_vals = {str(v).strip() for v in (mrule.get("orValues") or []) if str(v).strip()}
            pat_ok = bool(req_pats and any(re.search(rp, sp_f, flags=re.IGNORECASE) for rp in req_pats))
            cid_ok = bool(req_cids and str(mslot.get("conceptId") or "") in req_cids)
            val_ok = bool(req_vals and str(mslot.get("value") or "") in req_vals)
            if pat_ok or cid_ok or val_ok or (not req_pats and not req_cids and not req_vals):
                skip_pre_pats = [str(p) for p in (mrule.get("skipPrecededByPatterns") or []) if str(p).strip()]
                if skip_pre_pats:
                    def _cond_mask(m_obj: re.Match[str], _pats: list[str] = skip_pre_pats) -> str:
                        pre = masked[max(0, m_obj.start() - 10) : m_obj.start()]
                        if any(re.search(sp_p, pre, flags=re.IGNORECASE) for sp_p in _pats):
                            return m_obj.group(0)
                        return " " * len(m_obj.group(0))
                    masked = re.sub(re.escape(sp_f), _cond_mask, masked, flags=re.IGNORECASE)
                else:
                    masked = re.sub(re.escape(sp_f), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
        return masked

    def _find_delimited_list_first(
        attr: dict[str, Any],
        dl_cfg: dict[str, Any],
    ) -> tuple[str, str, str, str] | None:
        """Scan configured text fields for an explicit delimiter-separated concept list and return its first item."""
        if compiled.lexicon is None:
            return None
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        dl_fields = [str(f) for f in (dl_cfg.get("fields") or ["title", "sku_name"]) if str(f)]
        delim_pat = str(dl_cfg.get("delimiterRegex") or r"[/／,，、+＋]+")
        min_valid = int(dl_cfg.get("minValidItems") or 2)
        dl_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
        if dl_cfg.get("rejectConceptIds"):
            dl_pol["rejectConceptIds"] = sorted(set(dl_pol.get("rejectConceptIds") or ()) | set(dl_cfg["rejectConceptIds"]))
        if dl_cfg.get("rejectAncestorConceptIds"):
            dl_pol["rejectAncestorConceptIds"] = sorted(
                set(dl_pol.get("rejectAncestorConceptIds") or ()) | set(dl_cfg["rejectAncestorConceptIds"])
            )
        sec_item_attrs = [str(a).strip() for a in (dl_cfg.get("secondaryItemAttrs") or []) if str(a).strip()]
        allow_sec_phrase = bool(dl_cfg.get("allowSecondaryItemPhraseMatch", False))
        sec_phrase_pol = {"allowSubstringScan": True, "minScanSurfaceLen": 2}
        run_re = re.compile(
            rf"[^\s;；。:：|()（）\[\]【】/／,，、+＋]+(?:\s*(?:{delim_pat})\s*[^\s;；。:：|()（）\[\]【】/／,，、+＋]+)+"
        )
        split_re = re.compile(delim_pat)

        for fk in dl_fields:
            ftxt = field_texts.get(fk, "")
            if not ftxt:
                continue
            masked = _mask_text_for_scan(ftxt, dl_cfg)
            for m in run_re.finditer(masked):
                raw_run = m.group(0).strip()
                if not raw_run:
                    continue
                has_ws = any(ch.isspace() for ch in raw_run)
                segs = [s.strip() for s in split_re.split(raw_run) if s.strip()]
                if len(segs) < min_valid:
                    continue
                # Distinguish list-item membership (any valid concept of target/secondary attrs) from valid head items
                head_hits: list[Any] = []
                member_flags: list[bool] = []
                for seg in segs:
                    h = compiled.lexicon.lookup(code, seg, category=branch_cat)
                    if h.matched and h.concept_id and h.canonical_label:
                        member_flags.append(True)
                        head_hits.append(h if compiled.lexicon._hit_allowed_by_policy(h, dl_pol) else None)
                    else:
                        is_mem = False
                        if sec_item_attrs:
                            for sa in sec_item_attrs:
                                sh = compiled.lexicon.lookup(sa, seg, category=branch_cat)
                                if sh.matched and sh.concept_id:
                                    is_mem = True
                                    break
                        if not is_mem and allow_sec_phrase:
                            ph = compiled.lexicon.resolve_phrase(code, seg, category=branch_cat, policy=sec_phrase_pol)
                            if ph.matched and ph.concept_id:
                                is_mem = True
                        member_flags.append(is_mem)
                        head_hits.append(None)

                chosen_hit = None
                chosen_span = raw_run
                valid_count = sum(1 for ok_m in member_flags if ok_m)
                if not has_ws and head_hits[0] is not None and valid_count >= min_valid and valid_count * 2 >= len(segs):
                    chosen_hit = head_hits[0]
                    chosen_span = raw_run
                else:
                    # Find first maximal contiguous sub-run of valid member items whose first item is a valid head
                    run_start = -1
                    for idx_s, ok_m in enumerate(member_flags):
                        if ok_m:
                            if run_start < 0:
                                run_start = idx_s
                        else:
                            if run_start >= 0 and (idx_s - run_start) >= min_valid and head_hits[run_start] is not None:
                                chosen_hit = head_hits[run_start]
                                chosen_span = "/".join(segs[run_start:idx_s]) if has_ws else raw_run
                                break
                            run_start = -1
                    if chosen_hit is None and run_start >= 0 and (len(member_flags) - run_start) >= min_valid and head_hits[run_start] is not None:
                        chosen_hit = head_hits[run_start]
                        chosen_span = "/".join(segs[run_start:]) if has_ws else raw_run

                if chosen_hit is not None and chosen_hit.concept_id and chosen_hit.canonical_label:
                    probe = {
                        "status": "ok",
                        "source": "text",
                        "sourceField": fk,
                        "span": chosen_span,
                        "value": chosen_hit.canonical_label,
                    }
                    ok_ctx, _ = _check_part_and_local_context(
                        code, probe, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
                    )
                    if ok_ctx:
                        return (chosen_hit.canonical_label, chosen_hit.concept_id, chosen_span, fk)
        return None

    def _run_fallback_scan_for_attr(attr: dict[str, Any], fb_cfg: dict[str, Any], *, exclude_secondary_set: set[str] | None = None) -> tuple[str, str, str] | None:
        if isinstance(fb_cfg.get("passes"), list) and fb_cfg["passes"]:
            base_cfg = {k: v for k, v in fb_cfg.items() if k != "passes"}
            for pass_cfg in fb_cfg["passes"]:
                if not isinstance(pass_cfg, dict):
                    continue
                merged_pass = {**base_cfg, **pass_cfg}
                res_p = _run_fallback_scan_for_attr(attr, merged_pass, exclude_secondary_set=exclude_secondary_set)
                if res_p is not None:
                    return res_p
            return None

        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        fb_fields = [str(f) for f in (fb_cfg.get("fields") or []) if str(f)]
        fb_mode = str(fb_cfg.get("mode") or "coarse_rules").strip().lower()
        fb_excludes = [str(p) for p in (fb_cfg.get("excludePatterns") or []) if str(p).strip()]
        fb_req_match = [str(p) for p in (fb_cfg.get("requireMatchPatterns") or []) if str(p).strip()]
        found_fb: tuple[str, str, str] | None = None

        for fk in fb_fields:
            ftxt = field_texts.get(fk, "")
            if not ftxt:
                continue
            masked = _mask_text_for_scan(ftxt, fb_cfg)
            if fb_mode == "coarse_rules":
                rules = pcfg.get("coarseCategoryRules") or []
                for rule in rules:
                    cat = str(rule.get("category") or "").strip()
                    if not cat:
                        continue
                    pats = sorted([str(p) for p in (rule.get("patterns") or []) if str(p).strip()], key=len, reverse=True)
                    for pat in pats:
                        m = re.search(pat, masked, flags=re.IGNORECASE)
                        if not m:
                            continue
                        sp = m.group(0).strip()
                        if not sp:
                            continue
                        if fb_excludes and any(re.search(ep, sp, flags=re.IGNORECASE) for ep in fb_excludes):
                            continue
                        chk = _parse_slot_value(attr, cat, compiled, branch_cat=branch_cat, span=sp, source_field=fk)
                        if chk["status"] == "ok" and chk.get("value"):
                            probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": str(chk["value"])}
                            ok_ctx, _ = _check_part_and_local_context(
                                code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                            )
                            if ok_ctx:
                                found_fb = (str(chk["value"]), sp, fk)
                                break
                    if found_fb:
                        break
            elif fb_mode == "terms":
                terms = sorted([str(t).strip() for t in (fb_cfg.get("terms") or []) if str(t).strip()], key=len, reverse=True)
                term_map = fb_cfg.get("termMap") or {}
                for term in terms:
                    term_f = fold_fn(term) if fold_fn is not None else term
                    m = re.search(re.escape(term_f), masked, flags=re.IGNORECASE)
                    if not m:
                        continue
                    sp = m.group(0).strip()
                    ctx_start = max(0, m.start() - 3)
                    ctx_end = min(len(masked), m.end() + 2)
                    local_ctx = masked[ctx_start:ctx_end]
                    if fb_excludes and any(re.search(ep, local_ctx, flags=re.IGNORECASE) for ep in fb_excludes):
                        continue
                    target_val = str(term_map.get(term) or sp)
                    chk = _parse_slot_value(attr, target_val, compiled, branch_cat=branch_cat, span=sp, source_field=fk)
                    if chk["status"] == "ok" and chk.get("value"):
                        final_v = str(chk["value"])
                        if pcfg.get("canonicalizeToCoarse"):
                            v_ent = (compiled.vocab_by_attr_scope.get((code, "")) or {}).get(normalize_alias_key(final_v))
                            if v_ent is not None:
                                final_v = v_ent.canonical_name
                            else:
                                dc = derive_coarse_category(final_v, pcfg)
                                if dc:
                                    final_v = dc
                        probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": final_v}
                        ok_ctx, _ = _check_part_and_local_context(
                            code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                        )
                        if ok_ctx:
                            lex_pol_t = dict(pcfg.get("lexiconResolvePolicy") or {})
                            if compiled.lexicon is not None and lex_pol_t.get("preferLongerEnclosingSurface"):
                                enc_t = compiled.lexicon.find_longer_enclosing_surface(
                                    code, masked, sp, category=branch_cat, policy=lex_pol_t
                                )
                                if enc_t is not None:
                                    _ecid, elabel, everb, _esurf = enc_t
                                    probe_et = {"status": "ok", "source": "text", "sourceField": fk, "span": everb, "value": elabel}
                                    ok_et, _ = _check_part_and_local_context(
                                        code, probe_et, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                                    )
                                    if ok_et:
                                        final_v, sp = elabel, everb
                            found_fb = (final_v, sp, fk)
                            break
            elif fb_mode == "lexicon_scan" and compiled.lexicon is not None:
                lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
                lex_pol.setdefault("minScanSurfaceLen", int(fb_cfg.get("minScanSurfaceLen") or 2))
                if fb_cfg.get("negativePrefixPatterns"):
                    lex_pol["negativePrefixPatterns"] = list(
                        dict.fromkeys([*(lex_pol.get("negativePrefixPatterns") or ()), *fb_cfg["negativePrefixPatterns"]])
                    )
                if fb_cfg.get("negativeSuffixPatterns"):
                    lex_pol["negativeSuffixPatterns"] = list(
                        dict.fromkeys([*(lex_pol.get("negativeSuffixPatterns") or ()), *fb_cfg["negativeSuffixPatterns"]])
                    )
                if fb_cfg.get("rejectConceptIds"):
                    lex_pol["rejectConceptIds"] = sorted(set(lex_pol.get("rejectConceptIds") or ()) | set(fb_cfg["rejectConceptIds"]))
                if fb_cfg.get("rejectAncestorConceptIds"):
                    lex_pol["rejectAncestorConceptIds"] = sorted(set(lex_pol.get("rejectAncestorConceptIds") or ()) | set(fb_cfg["rejectAncestorConceptIds"]))
                priority_cids = [str(x) for x in (fb_cfg.get("priorityConceptIds") or []) if str(x)]
                pre_masked = apply_pre_normalize_patterns(masked, lex_pol.get("preNormalizePatterns"))
                norm_masked_for_gap, norm_masked_spans = compiled.lexicon.normalize_with_spans(pre_masked, attr_code=code)
                scanned_hits = compiled.lexicon._scan_clause_concepts(
                    code, pre_masked, category=branch_cat, policy=lex_pol, max_hits=12
                )
                valid_hits: list[tuple[int, int, str, str]] = []
                for pos_s, pos_e, scid, ssurf in scanned_hits:
                    verbatim_sp = ssurf
                    if 0 <= pos_s < pos_e <= len(norm_masked_spans):
                        o_s = norm_masked_spans[pos_s][0]
                        o_e = norm_masked_spans[pos_e - 1][1]
                        cand_sp = pre_masked[o_s:o_e].strip()
                        if cand_sp and cand_sp in ftxt:
                            verbatim_sp = cand_sp
                    if fb_excludes and any(re.search(ep, ssurf, flags=re.IGNORECASE) or re.search(ep, verbatim_sp, flags=re.IGNORECASE) for ep in fb_excludes):
                        continue
                    if fb_req_match and not any(re.search(rp, ssurf, flags=re.IGNORECASE) or re.search(rp, verbatim_sp, flags=re.IGNORECASE) for rp in fb_req_match):
                        continue
                    clabel = compiled.lexicon.concepts[scid].canonical_label
                    if exclude_secondary_set and normalize_alias_key(clabel) in exclude_secondary_set:
                        continue
                    probe = {"status": "ok", "source": "text", "sourceField": fk, "span": verbatim_sp, "value": clabel}
                    ok_ctx, _ = _check_part_and_local_context(
                        code, probe, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
                    )
                    if ok_ctx:
                        valid_hits.append((pos_s, pos_e, scid, verbatim_sp))
                if valid_hits:
                    multi_target = str(lex_pol.get("multiDistinctTargetConceptId") or "").strip()
                    if multi_target and multi_target in compiled.lexicon.concepts and len(valid_hits) >= 2:
                        split_re = re.compile(r"^(?:\s|" + str(lex_pol.get("multiSplitRegex") or r"[/／、,，;；+＋&＆与和及配拼撞]+") + r")+$")
                        allow_adj = bool(lex_pol.get("detectConcatenatedMultiDistinct")) and bool(fb_cfg.get("allowAdjacentConcatMulti", True))
                        for hi in range(len(valid_hits) - 1):
                            _, end_a, cid_a, surf_a = valid_hits[hi]
                            st_b, _, cid_b, surf_b = valid_hits[hi + 1]
                            if cid_a == cid_b:
                                continue
                            gap = norm_masked_for_gap[end_a:st_b]
                            if (gap and split_re.fullmatch(gap)) or (gap == "" and allow_adj and len(surf_a) >= 2 and len(surf_b) >= 2):
                                _, mlabel = compiled.lexicon._canonical_output_for(code, multi_target)
                                found_fb = (mlabel, f"{surf_a}{gap}{surf_b}", fk)
                                break
                    if found_fb is None:
                        chosen_hit = None
                        for pcid in priority_cids:
                            for h_item in valid_hits:
                                if h_item[2] == pcid:
                                    chosen_hit = h_item
                                    break
                            if chosen_hit:
                                break
                        if chosen_hit is None:
                            chosen_hit = valid_hits[0]
                        _, _, ccid, csurf = chosen_hit
                        found_fb = (compiled.lexicon.concepts[ccid].canonical_label, csurf, fk)
                elif fb_cfg.get("allowStandaloneTokenScan") and not fb_req_match:
                    excl_toks = {
                        compiled.lexicon.normalize(str(x), attr_code=code)
                        for x in (fb_cfg.get("excludeStandaloneTokens") or [])
                        if str(x).strip()
                    }
                    tok_pol = {**lex_pol, "allowSubstringScan": False}
                    for raw_tok in re.split(r"[\s,，;；()（）\[\]【】]+", pre_masked):
                        tok = raw_tok.strip()
                        if not tok:
                            continue
                        if tok.isascii():
                            continue
                        tok_nk = compiled.lexicon.normalize(tok, attr_code=code)
                        if not tok_nk or tok_nk in excl_toks:
                            continue
                        if fb_excludes and any(re.search(ep, tok, flags=re.IGNORECASE) for ep in fb_excludes):
                            continue
                        thit = compiled.lexicon.lookup(code, tok, category=branch_cat)
                        if not thit.matched:
                            thit = compiled.lexicon.resolve_phrase(code, tok, category=branch_cat, policy=tok_pol)
                        if not (thit.matched and thit.concept_id and thit.canonical_label):
                            continue
                        if not compiled.lexicon._hit_allowed_by_policy(thit, lex_pol):
                            continue
                        if exclude_secondary_set and normalize_alias_key(thit.canonical_label) in exclude_secondary_set:
                            continue
                        probe = {"status": "ok", "source": "text", "sourceField": fk, "span": tok, "value": thit.canonical_label}
                        ok_ctx, _ = _check_part_and_local_context(
                            code, probe, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
                        )
                        if ok_ctx:
                            found_fb = (thit.canonical_label, tok, fk)
                            break
            elif fb_mode == "brand_series_scan" and compiled.lexicon is not None and brand_cid:
                min_slen = int(fb_cfg.get("minSeriesScanLen") or 2)
                min_ascii_slen = int(fb_cfg.get("minAsciiSeriesScanLen") or 3)
                excl_surfs = {
                    compiled.lexicon.normalize(str(x), attr_code=code)
                    for x in (fb_cfg.get("excludeScanSurfaces") or [])
                    if str(x).strip()
                }
                norm_masked = compiled.lexicon.normalize(masked, attr_code=code)
                norm_raw_fb = compiled.lexicon.normalize(fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt), attr_code=code)
                rej_keys = compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or [])
                lex_pol_s = dict(pcfg.get("lexiconResolvePolicy") or {})
                scope_codes_fb = [str(sc) for sc in (attr.get("scopeAttrCodes") or []) if str(sc).strip()]
                scope_surfs_fb = (
                    _collect_scope_attr_surfaces(
                        compiled, branch, field_texts, final_attrs, binding, scope_codes_fb, brand_cid, fold_fn=fold_fn
                    )
                    if scope_codes_fb and pcfg.get("rejectTextOnlyInScopeAttrSpan")
                    else ()
                )
                brand_series_rows = compiled.lexicon.brand_scoped_series_surfaces(brand_cid, category=branch_cat)
                target_nks_fb = frozenset(r[0] for r in brand_series_rows)
                scope_spans_fb = (
                    _find_scope_attr_spans_in_norm_text(norm_masked, scope_surfs_fb, target_surfaces_norm=target_nks_fb)
                    if scope_surfs_fb
                    else []
                )
                raw_scope_spans_fb = (
                    _find_scope_attr_spans_in_norm_text(norm_raw_fb, scope_surfs_fb, target_surfaces_norm=target_nks_fb)
                    if (scope_surfs_fb and norm_raw_fb)
                    else []
                )
                for nk, surf, scid in brand_series_rows:
                    if len(nk) < min_slen or nk in rej_keys or nk in excl_surfs:
                        continue
                    if nk.isascii() and len(nk) < min_ascii_slen:
                        continue
                    if not _has_occurrence_outside_spans(norm_masked, nk, scope_spans_fb):
                        continue
                    if raw_scope_spans_fb and not _has_occurrence_outside_spans(norm_raw_fb, nk, raw_scope_spans_fb):
                        continue
                    ent = compiled.lexicon.concepts.get(scid)
                    if ent is None:
                        continue
                    cand_label = ent.canonical_label
                    gloss_fb = compiled.lexicon.resolve_latin_cjk_gloss(
                        code, cand_label, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol_s
                    )
                    if gloss_fb is not None and gloss_fb.matched and gloss_fb.canonical_label:
                        cand_label = gloss_fb.canonical_label
                    chk = _parse_slot_value(
                        attr, cand_label, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=fk
                    )
                    if chk["status"] == "ok" and chk.get("value"):
                        found_fb = (cand_label, surf, fk)
                        break
            elif fb_mode == "identifier_scan":
                tok_re = re.compile(str(fb_cfg.get("tokenRegex") or r"(?<![A-Za-z0-9])([A-Za-z0-9][A-Za-z0-9\-_./]{2,31})(?![A-Za-z0-9])"))
                rej_tail_pat = str(fb_cfg.get("rejectTrailingContextRegex") or "").strip()
                rej_tail_re = re.compile(rej_tail_pat, re.IGNORECASE) if rej_tail_pat else None
                min_scan_len = int(fb_cfg.get("minScanLen") or 5)
                min_mixed_len = int(fb_cfg.get("minMixedScanLen") or 4)
                direction = str(fb_cfg.get("scanDirection") or "rtl").strip().lower()
                matches = list(tok_re.finditer(masked))
                if direction == "rtl":
                    matches.reverse()
                rej_lex_keys_id = (
                    compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconConceptAttrs") or [])
                    if compiled.lexicon is not None and pcfg.get("rejectLexiconConceptAttrs")
                    else frozenset()
                )
                for m_tok in matches:
                    cand_tok = m_tok.group(1).strip("-_./")
                    if not cand_tok:
                        continue
                    after_ctx = masked[m_tok.end() : min(len(masked), m_tok.end() + 8)]
                    if rej_tail_re is not None and rej_tail_re.match(after_ctx):
                        continue
                    if not re.search(r"\d", cand_tok):
                        continue
                    # Walk leftwards across immediately preceding valid space-separated code segments
                    # (e.g. "654321 AAA01" or "XX1234 Y00001 99999" when scanning right-to-left)
                    anchor_tok = cand_tok
                    anchor_start = m_tok.start(1)
                    if pcfg.get("extendSpaceCodeSegments"):
                        seg_pat_l = str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,8}$")
                        req_upper_l = bool(pcfg.get("spaceSegmentRequireUppercase", False))
                        max_left = int(pcfg.get("spaceSegmentMaxExtra") or 3)
                        rej_pats_l = [str(p) for p in (pcfg.get("spaceSegmentRejectPatterns") or []) if str(p).strip()]
                        rej_words_l = {str(w).strip().casefold() for w in (pcfg.get("spaceSegmentRejectWords") or []) if str(w).strip()}
                        rej_lex_l = (
                            compiled.lexicon.attr_norm_keys(pcfg.get("spaceSegmentRejectLexiconAttrs") or [])
                            if compiled.lexicon is not None and pcfg.get("spaceSegmentRejectLexiconAttrs")
                            else frozenset()
                        )
                        steps_l = 0
                        while steps_l < max_left and anchor_start > 0:
                            prefix_slice = masked[:anchor_start]
                            m_prev = re.search(r"(?:^|[^A-Za-z0-9\-_./])([A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*)\s+$", prefix_slice)
                            if not m_prev:
                                break
                            ptok = m_prev.group(1)
                            if ptok.casefold() in rej_words_l:
                                break
                            if req_upper_l and any(ch.islower() for ch in ptok):
                                break
                            if not re.fullmatch(seg_pat_l, ptok):
                                break
                            if any(re.search(rp, ptok, flags=re.IGNORECASE) for rp in rej_pats_l):
                                break
                            if rej_lex_l and compiled.lexicon is not None and compiled.lexicon.normalize(ptok) in rej_lex_l:
                                break
                            anchor_tok = ptok
                            anchor_start = m_prev.start(1)
                            steps_l += 1
                    extended = _extend_unbroken_identifier_in_field(
                        anchor_tok, masked[anchor_start:], pcfg, compiled=compiled, branch_cat=branch_cat
                    )
                    chk = parse_identifier_value(extended, pcfg, from_structured=False)
                    if chk["status"] != "ok" or not chk.get("value"):
                        continue
                    val_id = str(chk["value"])
                    has_alpha_id = bool(re.search(r"[A-Za-z]", val_id))
                    digit_cnt = len(re.findall(r"\d", val_id))
                    is_multi_seg = " " in val_id or any(ch in val_id for ch in "-_./")
                    if len(val_id) < min_scan_len:
                        if not (has_alpha_id and digit_cnt >= 2 and len(val_id) >= min_mixed_len) and not is_multi_seg:
                            continue
                    if compiled.lexicon is not None and compiled.lexicon.is_open_value_attr(code):
                        ok_ov, _, _ = compiled.lexicon.validate_open_value(
                            code,
                            val_id,
                            strip_prefix_regex=pcfg.get("openStripPrefixRegex"),
                            strip_trailing_token_regex=pcfg.get("openStripTrailingTokenRegex"),
                        )
                        if not ok_ov:
                            continue
                    if rej_lex_keys_id and compiled.lexicon is not None and compiled.lexicon.normalize(val_id, attr_code=code) in rej_lex_keys_id:
                        continue
                    val_loose = normalize_loose(val_id)
                    collision = False
                    for ref_code in pcfg.get("rejectMatchesAttr") or []:
                        other = final_attrs.get(str(ref_code))
                        if other and other.get("status") == "ok" and isinstance(other.get("value"), str):
                            if val_loose in {normalize_loose(other["value"]), normalize_loose(str(other.get("span") or ""))}:
                                collision = True
                                break
                    if collision:
                        continue
                    for ref_code in pcfg.get("rejectAttrPlusShortNum") or []:
                        other = final_attrs.get(str(ref_code))
                        if other and other.get("status") == "ok" and isinstance(other.get("value"), str):
                            on = normalize_loose(other["value"])
                            if len(on) >= 2 and (re.fullmatch(rf"{re.escape(on)}\d{{1,2}}", val_loose) or re.fullmatch(rf"\d{{1,2}}{re.escape(on)}", val_loose)):
                                collision = True
                                break
                    if collision:
                        continue
                    found_fb = (val_id, extended, fk)
                    break
            elif fb_mode == "measure_scan":
                m_regexes = [str(p) for p in (fb_cfg.get("measureRegexes") or []) if str(p).strip()]
                for mpat in m_regexes:
                    for mm in re.finditer(mpat, masked, flags=re.IGNORECASE):
                        sp = mm.group(0).strip()
                        if not sp:
                            continue
                        if fb_excludes and any(re.search(ep, sp, flags=re.IGNORECASE) for ep in fb_excludes):
                            continue
                        chk = parse_decimal_measure(sp, pcfg)
                        if chk["status"] == "ok" and chk.get("value"):
                            probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": str(chk["value"])}
                            ok_ctx, _ = _check_part_and_local_context(
                                code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                            )
                            if ok_ctx:
                                found_fb = (str(chk["value"]), sp, fk)
                                break
                    if found_fb:
                        break
            if found_fb:
                break
        return found_fb

    # Post-pass 2.5: deterministic CPU coarse->fine refinement scan, secondary-structured override, fallback scans, and conflict checks
    deferred_series_attrs: list[dict[str, Any]] = []
    deferred_identifier_attrs: list[dict[str, Any]] = []
    deferred_primary_attrs: list[dict[str, Any]] = []

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")

        # (a0) Secondary-structured override (e.g. secondary-part value in structured field overridden by primary value in text)
        if (
            cur_slot
            and cur_slot.get("status") == "ok"
            and cur_slot.get("isSecondaryStructured")
            and isinstance(fb_cfg, dict)
        ):
            sec_set = {normalize_alias_key(str(x)) for x in (pcfg.get("secondaryStructuredValues") or []) if str(x).strip()}
            ov_fb = _run_fallback_scan_for_attr(attr, fb_cfg, exclude_secondary_set=sec_set)
            if ov_fb:
                ov_val, ov_span, ov_fk = ov_fb
                cur_slot["overrodeSecondaryStructured"] = cur_slot["value"]
                cur_slot["rawValue"] = ov_span
                cur_slot["value"] = ov_val
                cur_slot["values"] = [ov_val]
                cur_slot["parsedValue"] = ov_val
                cur_slot["source"] = "text"
                cur_slot["sourceField"] = ov_fk
                cur_slot["span"] = ov_span
                cur_slot.pop("isSecondaryStructured", None)
                cur_slot.pop("conceptId", None)

        # (a) Deterministic CPU refinement from declared text fields for coarse structured/text values
        refine_fields = [str(f) for f in (pcfg.get("cpuRefineFromFields") or []) if str(f)]
        allow_refine_src = cur_slot and (
            cur_slot.get("source") == "structured"
            or (cur_slot.get("source") == "text" and bool(pcfg.get("cpuRefineTextToo", False)))
        )
        if (
            refine_fields
            and cur_slot
            and cur_slot.get("status") == "ok"
            and allow_refine_src
            and isinstance(cur_slot.get("value"), str)
        ):
            is_coarse_now = is_coarse_value(cur_slot["value"], pcfg)
            cand_children: list[str] = []
            s_norm = normalize_loose(cur_slot["value"])
            s_norms_for_fam = {s_norm}
            lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
            cur_hit_cid: str | None = None
            desc_set: set[str] = set()
            if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code) and pcfg.get("refineViaLexiconHierarchy", True):
                cur_hit = compiled.lexicon.resolve_phrase(code, cur_slot["value"], category=branch_cat, policy=lex_pol)
                if cur_hit.matched and cur_hit.concept_id:
                    cur_hit_cid = cur_hit.concept_id
                    if cur_hit.canonical_label:
                        s_norms_for_fam.add(normalize_loose(cur_hit.canonical_label))
                        if is_coarse_value(cur_hit.canonical_label, pcfg):
                            is_coarse_now = True
                    descs = compiled.lexicon.descendants_of(cur_hit.concept_id)
                    if descs:
                        is_coarse_now = True
                        desc_set = set(descs)
                        for dcid in descs:
                            dent = compiled.lexicon.concepts.get(dcid)
                            if dent is not None and code in dent.attributes:
                                for surf in dent.surfaces:
                                    cs = nfkc_clean(surf)
                                    if len(cs) >= 2 and normalize_loose(cs) not in s_norms_for_fam:
                                        cand_children.append(cs)
                        if lex_pol.get("enableUniqueChildTailMatch"):
                            for tnk, tsurf, tcid in compiled.lexicon.derived_unique_child_tails_for(code, category=branch_cat):
                                if tcid in desc_set and normalize_loose(tsurf) not in s_norms_for_fam:
                                    cand_children.append(tsurf)
            families = pcfg.get("refinementFamilies") or {}
            for fh, chs in families.items():
                if normalize_loose(str(fh)) in s_norms_for_fam:
                    for ch in chs or []:
                        cs = nfkc_clean(ch)
                        if not cs or normalize_loose(cs) in s_norms_for_fam:
                            continue
                        if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
                            ch_hit = compiled.lexicon.resolve_phrase(code, cs, category=branch_cat, policy=lex_pol)
                            if not ch_hit.matched:
                                continue
                        cand_children.append(cs)
            if is_coarse_now and cand_children:
                ordered_children = list(dict.fromkeys(cand_children))
                matched_ref: tuple[str, str, str] | None = None
                refine_mask_cfg = fb_cfg if isinstance(fb_cfg, dict) else {}
                prefer_desc_ref = bool(lex_pol.get("preferMostSpecificAmongRelated", True))
                use_tail_ref = bool(lex_pol.get("enableUniqueChildTailMatch", False))
                neg_suf_ref = [re.compile(str(p), re.IGNORECASE) for p in (lex_pol.get("negativeSuffixPatterns") or ()) if str(p).strip()]
                neg_pre_ref = [re.compile(str(p), re.IGNORECASE) for p in (lex_pol.get("negativePrefixPatterns") or ()) if str(p).strip()]
                for rf in refine_fields:
                    ftxt = field_texts.get(rf, "")
                    if not ftxt:
                        continue
                    clean_ft = _mask_text_for_scan(ftxt, refine_mask_cfg) if refine_mask_cfg else (fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt))
                    if lex_pol.get("preNormalizePatterns"):
                        clean_ft = apply_pre_normalize_patterns(clean_ft, lex_pol.get("preNormalizePatterns"))
                    # Use R9.1 whitespace-normalized matching with verbatim span provenance when lexicon is active
                    field_matches: list[tuple[int, int, int, str, str, str | None]] = []
                    if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
                        norm_ft, orig_spans = compiled.lexicon.normalize_with_spans(clean_ft, attr_code=code)
                        if not norm_ft:
                            continue
                        eff_children = list(ordered_children)
                        if use_tail_ref and cur_hit_cid:
                            seen_ec = set(eff_children)
                            for tok in re.split(r"[\s,，;；/／、()（）\[\]【】+＋:：]+", clean_ft):
                                tok_c = tok.strip()
                                if len(tok_c) < 3 or tok_c in seen_ec:
                                    continue
                                thit = compiled.lexicon._lookup_unique_child_tail(code, tok_c, category=branch_cat, policy=lex_pol)
                                if thit is not None and thit.matched and thit.concept_id and compiled.lexicon.is_descendant(thit.concept_id, cur_hit_cid):
                                    seen_ec.add(tok_c)
                                    eff_children.append(tok_c)
                        seen_norm_ch: set[str] = set()
                        for vocab_rank, ch in enumerate(eff_children):
                            ch_f = fold_fn(ch) if fold_fn is not None else ch
                            norm_ch = compiled.lexicon.normalize(ch_f, attr_code=code)
                            if not norm_ch or norm_ch in seen_norm_ch:
                                continue
                            seen_norm_ch.add(norm_ch)
                            search_from = 0
                            while search_from < len(norm_ft):
                                m_st = norm_ft.find(norm_ch, search_from)
                                if m_st < 0:
                                    break
                                m_en = m_st + len(norm_ch)
                                search_from = m_st + 1
                                if not _ascii_boundary_ok(norm_ft, m_st, m_en):
                                    continue
                                if neg_pre_ref and any(rx.search(norm_ft[max(0, m_st - 8) : m_st]) for rx in neg_pre_ref):
                                    continue
                                if neg_suf_ref and any(rx.search(norm_ft[m_en : min(len(norm_ft), m_en + 8)]) for rx in neg_suf_ref):
                                    continue
                                o_st = orig_spans[m_st][0]
                                o_en = orig_spans[m_en - 1][1]
                                matched_text = clean_ft[o_st:o_en]
                                chk = _parse_slot_value(
                                    attr, matched_text, compiled, branch_cat=branch_cat, span=matched_text, source_field=rf
                                )
                                if chk["status"] != "ok" or not chk.get("value"):
                                    continue
                                parsed_v = str(chk["value"])
                                probe_slot = {
                                    "status": "ok",
                                    "source": "text",
                                    "sourceField": rf,
                                    "span": matched_text,
                                    "value": parsed_v,
                                }
                                ok_ctx, _ = _check_part_and_local_context(
                                    code, probe_slot, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                                )
                                if not ok_ctx:
                                    continue
                                c_hit = compiled.lexicon.resolve_phrase(
                                    code, parsed_v, category=branch_cat, policy=lex_pol
                                )
                                if not (c_hit.matched and c_hit.concept_id):
                                    continue
                                field_matches.append((m_st, m_en, vocab_rank, parsed_v, matched_text, c_hit.concept_id))
                    else:
                        for vocab_rank, ch in enumerate(ordered_children):
                            ch_f = fold_fn(ch) if fold_fn is not None else ch
                            is_ascii_word = bool(ch_f.isascii() and ch_f.replace(" ", "").isalnum())
                            for m in re.finditer(re.escape(ch_f), clean_ft, flags=re.IGNORECASE):
                                if is_ascii_word:
                                    if m.start() > 0 and clean_ft[m.start() - 1].isascii() and clean_ft[m.start() - 1].isalnum():
                                        continue
                                    if m.end() < len(clean_ft) and clean_ft[m.end()].isascii() and clean_ft[m.end()].isalnum():
                                        continue
                                matched_text = m.group(0)
                                chk = _parse_slot_value(
                                    attr, matched_text, compiled, branch_cat=branch_cat, span=matched_text, source_field=rf
                                )
                                if chk["status"] != "ok" or not chk.get("value"):
                                    continue
                                parsed_v = str(chk["value"])
                                probe_slot = {
                                    "status": "ok",
                                    "source": "text",
                                    "sourceField": rf,
                                    "span": matched_text,
                                    "value": parsed_v,
                                }
                                ok_ctx, _ = _check_part_and_local_context(
                                    code, probe_slot, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn
                                )
                                if not ok_ctx:
                                    continue
                                field_matches.append((m.start(), m.end(), vocab_rank, parsed_v, matched_text, None))
                    if field_matches:
                        # Drop matches strictly contained inside a longer match at the same span (longer enclosing surface wins!)
                        non_dominated = [
                            item
                            for item in field_matches
                            if not any(
                                other[0] <= item[0] and item[1] <= other[1] and (other[1] - other[0]) > (item[1] - item[0])
                                for other in field_matches
                            )
                        ]
                        non_dominated.sort(key=lambda item: (item[0], -(item[1] - item[0]), item[2]))
                        chosen = non_dominated[0]
                        if compiled.lexicon is not None and prefer_desc_ref and chosen[5]:
                            for cand_item in non_dominated[1:]:
                                if (
                                    cand_item[5]
                                    and cand_item[5] != chosen[5]
                                    and compiled.lexicon.is_descendant(cand_item[5], chosen[5])
                                ):
                                    chosen = cand_item
                        matched_ref = (chosen[3], chosen[4], rf)
                        break
                if matched_ref:
                    ref_val, ref_span, ref_fk = matched_ref
                    cur_slot["refinedFromStructured"] = cur_slot["value"]
                    cur_slot["rawValue"] = ref_span
                    cur_slot["value"] = ref_val
                    cur_slot["values"] = [ref_val]
                    cur_slot["parsedValue"] = ref_val
                    cur_slot["source"] = "text"
                    cur_slot["sourceField"] = ref_fk
                    cur_slot["span"] = ref_span
                    cur_slot.pop("conceptId", None)

        # (a2) Longer enclosing concept surface upgrade (R9.1 whitespace-normalized)
        lex_pol_a2 = dict(pcfg.get("lexiconResolvePolicy") or {})
        if (
            compiled.lexicon is not None
            and not compiled.lexicon.is_open_value_attr(code)
            and lex_pol_a2.get("preferLongerEnclosingSurface")
            and cur_slot
            and cur_slot.get("status") == "ok"
            and isinstance(cur_slot.get("value"), str)
            and cur_slot.get("source") in ("text", "structured")
        ):
            src_kind = str(cur_slot.get("source") or "")
            src_fk_cur = str(cur_slot.get("sourceField") or "")
            # For text slots check the citing field; for single-item refinable structured slots also check refine_fields
            check_fks_a2: list[str] = []
            if src_kind == "text" and src_fk_cur and src_fk_cur in field_texts:
                check_fks_a2.append(src_fk_cur)
            elif src_kind == "structured" and str(pcfg.get("structuredMode") or "").strip().lower() == "refinable":
                clause_split_a2 = str(lex_pol_a2.get("clauseSplitRegex") or r"[,，;；。\n]+")
                sub_split_a2 = str(lex_pol_a2.get("subSplitRegex") or r"[/／、+＋及与和配-]+")
                cur_val_str = str(cur_slot["value"])
                is_single_item = (
                    len([c for c in re.split(clause_split_a2, cur_val_str) if c.strip()]) <= 1
                    and len([s for s in re.split(sub_split_a2, cur_val_str) if s.strip()]) <= 1
                )
                if is_single_item:
                    for rf in refine_fields:
                        if rf in field_texts and rf not in check_fks_a2:
                            check_fks_a2.append(rf)
            if check_fks_a2:
                encl_mask_cfg = fb_cfg if isinstance(fb_cfg, dict) else {}
                target_surf_a2 = str(cur_slot.get("span") or cur_slot["value"]) if src_kind == "text" else str(cur_slot["value"])
                cur_hit_a2 = compiled.lexicon.resolve_phrase(code, cur_slot["value"], category=branch_cat, policy=lex_pol_a2)
                for fk_a2 in check_fks_a2:
                    ftxt_a2 = field_texts.get(fk_a2, "")
                    if not ftxt_a2:
                        continue
                    masked_a2 = _mask_text_for_scan(ftxt_a2, encl_mask_cfg) if encl_mask_cfg else (fold_fn(nfkc_clean(ftxt_a2)) if fold_fn is not None else nfkc_clean(ftxt_a2))
                    enc = compiled.lexicon.find_longer_enclosing_surface(
                        code, masked_a2, target_surf_a2, category=branch_cat, policy=lex_pol_a2
                    )
                    if enc is None and src_kind == "text" and target_surf_a2 != cur_slot["value"]:
                        enc = compiled.lexicon.find_longer_enclosing_surface(
                            code, masked_a2, str(cur_slot["value"]), category=branch_cat, policy=lex_pol_a2
                        )
                    if enc is not None:
                        enc_cid, enc_label, enc_verbatim, _enc_surf = enc
                        if cur_hit_a2.matched and cur_hit_a2.concept_id == enc_cid:
                            continue
                        probe_enc = {
                            "status": "ok",
                            "source": "text",
                            "sourceField": fk_a2,
                            "span": enc_verbatim,
                            "value": enc_label,
                        }
                        ok_enc_ctx, _ = _check_part_and_local_context(
                            code, probe_enc, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
                        )
                        if ok_enc_ctx:
                            if src_kind == "structured":
                                cur_slot["refinedFromStructured"] = cur_slot["value"]
                            cur_slot["rawValue"] = enc_verbatim
                            cur_slot["value"] = enc_label
                            cur_slot["values"] = [enc_label]
                            cur_slot["parsedValue"] = enc_label
                            cur_slot["source"] = "text"
                            cur_slot["sourceField"] = fk_a2
                            cur_slot["span"] = enc_verbatim
                            cur_slot["conceptId"] = enc_cid
                            break

        # (b) Unverifiable slash-range / dual-value detection on descriptive text (R3.1)
        if pcfg.get("unverifiableDetectPatterns") and (not cur_slot or cur_slot.get("status") == "missing"):
            detect_fields = [str(f) for f in (pcfg.get("unverifiableDetectFields") or desc_fields_ordered or ["title"]) if str(f)]
            for dfk in detect_fields:
                dft = field_texts.get(dfk, "")
                if not dft:
                    continue
                folded_dft = fold_fn(nfkc_clean(dft)) if fold_fn is not None else nfkc_clean(dft)
                for upat in pcfg.get("unverifiableDetectPatterns") or []:
                    m_u = re.search(str(upat), folded_dft, flags=re.IGNORECASE)
                    if m_u:
                        final_attrs[code] = _make_unverifiable_slot(
                            code,
                            label=str(pcfg.get("unverifiableLabel") or "无法判定"),
                            reason="slash_range_detected_in_text",
                            source_field=dfk,
                            span=m_u.group(0),
                        )
                        cur_slot = final_attrs[code]
                        break
                if cur_slot and cur_slot.get("status") == "unverifiable":
                    break

        # (b5) Declarative explicit delimited-list first-item priority override (R4.2 first-listed composite list)
        dl_cfg = pcfg.get("delimitedListOverride")
        if isinstance(dl_cfg, dict) and compiled.lexicon is not None:
            deriv_src_dl = str(pcfg.get("deriveFromAttr") or "").strip()
            deriv_src_ok = bool(
                deriv_src_dl
                and final_attrs.get(deriv_src_dl)
                and final_attrs[deriv_src_dl].get("status") == "ok"
            )
            skip_dl = (
                (dl_cfg.get("skipIfDerived", True) and ((cur_slot and cur_slot.get("source") == "derived") or deriv_src_ok))
                or (dl_cfg.get("skipIfStructured", True) and bool(cur_slot and cur_slot.get("status") == "ok" and cur_slot.get("source") == "structured"))
            )
            if not skip_dl:
                dl_hit = _find_delimited_list_first(attr, dl_cfg)
                if dl_hit is not None:
                    dl_val, dl_cid, dl_span, dl_fk = dl_hit
                    final_attrs[code] = {
                        "code": code,
                        "status": "ok",
                        "rawValue": dl_span,
                        "value": dl_val,
                        "values": [dl_val],
                        "conceptId": dl_cid,
                        "parsedValue": dl_val,
                        "source": "text",
                        "sourceField": dl_fk,
                        "span": dl_span,
                        "fromDelimitedList": True,
                    }
                    cur_slot = final_attrs[code]

        # (c) Config-driven deterministic fallback scan (defer series, identifier, and deferAfterPrimary scans)
        fb_mode_now = str(fb_cfg.get("mode") or "coarse_rules").strip().lower() if isinstance(fb_cfg, dict) else ""
        if fb_mode_now == "brand_series_scan" or pcfg.get("detectSeriesConflictWithText"):
            deferred_series_attrs.append(attr)
        elif fb_mode_now == "identifier_scan":
            deferred_identifier_attrs.append(attr)
        elif isinstance(fb_cfg, dict) and fb_cfg.get("deferAfterPrimary"):
            deferred_primary_attrs.append(attr)
        elif isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg)
            if found_fb:
                fb_val, fb_span, fb_fk = found_fb
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_span,
                    "value": fb_val,
                    "values": [fb_val],
                    "parsedValue": {"category": fb_val, "sourceValue": fb_span} if pcfg.get("canonicalizeToCoarse") else fb_val,
                    "source": "text",
                    "sourceField": fb_fk,
                    "span": fb_span,
                }
                cur_slot = final_attrs[code]

    # Phase B of Post-pass 2.5: deferred brand-scoped series fallback scan, sub-series refinement, & conflict checks
    for attr in deferred_series_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")

        # B0: Pre-validate text-sourced scoped entity slot against lexicon (including R6.2 CJK-gloss strip) so OOV
        # fragments (e.g. a lone sub-entity token or unstripped descriptive phrase) can be recovered by B1 + B2.
        if (
            compiled.lexicon is not None
            and cur_slot
            and cur_slot.get("status") == "ok"
            and cur_slot.get("source") == "text"
        ):
            probe_norm = _normalize_slot_with_lexicon(compiled, branch_cat, attr, dict(cur_slot), brand_cid=brand_cid)
            if probe_norm.get("status") == "ok":
                final_attrs[code] = probe_norm
                cur_slot = probe_norm
            else:
                final_attrs[code] = _make_missing_slot(code, reason=probe_norm.get("abstainReason"))
                cur_slot = final_attrs[code]

        # B1: Brand-scoped fallback scan when missing
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg)
            if found_fb:
                fb_val, fb_span, fb_fk = found_fb
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_span,
                    "value": fb_val,
                    "values": [fb_val],
                    "parsedValue": fb_val,
                    "source": "text",
                    "sourceField": fb_fk,
                    "span": fb_span,
                }
                cur_slot = final_attrs[code]

        # B2 & B3: Sub-entity refinement (contiguous & split parent+child) + structured vs descriptive-text conflict check
        if (
            compiled.lexicon is not None
            and brand_cid
            and cur_slot
            and cur_slot.get("status") == "ok"
            and isinstance(cur_slot.get("value"), str)
        ):
            cur_norm_probe = _normalize_slot_with_lexicon(compiled, branch_cat, attr, dict(cur_slot), brand_cid=brand_cid)
            cur_cid = cur_norm_probe.get("conceptId") if cur_norm_probe.get("status") == "ok" else None
            if cur_cid:
                cur_ent = compiled.lexicon.concepts.get(cur_cid)
                check_fields = [str(f) for f in (pcfg.get("conflictCheckFields") or desc_fields_ordered or ["title"]) if str(f)]
                combined_desc = " ".join(field_texts.get(cf, "") for cf in check_fields if field_texts.get(cf))
                masked_desc = _mask_text_for_scan(combined_desc, fb_cfg) if isinstance(fb_cfg, dict) else combined_desc
                norm_desc = compiled.lexicon.normalize(combined_desc, attr_code=code)
                norm_masked_desc = compiled.lexicon.normalize(masked_desc, attr_code=code)
                if norm_desc:
                    cur_in_desc = False
                    cur_matched_nk = ""
                    lex_pol_s = dict(pcfg.get("lexiconResolvePolicy") or {})
                    gloss_sfxs_norm = [
                        compiled.lexicon.normalize(str(x), attr_code=code)
                        for x in (lex_pol_s.get("glossStripSuffixes") or pcfg.get("splitSubSeriesCueSuffixes") or [])
                        if str(x).strip()
                    ]
                    cur_parent_nks: set[str] = set()
                    if cur_ent is not None:
                        c_nk = compiled.lexicon.normalize(cur_ent.canonical_label, attr_code=code)
                        if c_nk:
                            cur_parent_nks.add(c_nk)
                        for surf in cur_ent.surfaces:
                            snk = compiled.lexicon.normalize(surf, attr_code=code)
                            if not snk:
                                continue
                            base_snk = snk
                            for gsfx in gloss_sfxs_norm:
                                if gsfx and len(base_snk) > len(gsfx) and base_snk.endswith(gsfx):
                                    base_snk = base_snk[: -len(gsfx)].strip()
                            if base_snk and not (_LATIN_THEN_CJK_RE.fullmatch(surf.strip()) and not has_cjk(cur_ent.canonical_label)):
                                cur_parent_nks.add(base_snk)
                            if len(snk) >= 2:
                                pos_c = norm_desc.find(snk)
                                if pos_c >= 0 and _ascii_boundary_ok(norm_desc, pos_c, pos_c + len(snk)):
                                    cur_in_desc = True
                                    if len(snk) > len(cur_matched_nk):
                                        cur_matched_nk = snk

                    min_ascii_slen = int(fb_cfg.get("minAsciiSeriesScanLen") or 3) if isinstance(fb_cfg, dict) else 3
                    excl_surfs = (
                        {compiled.lexicon.normalize(str(x), attr_code=code) for x in (fb_cfg.get("excludeScanSurfaces") or []) if str(x).strip()}
                        if isinstance(fb_cfg, dict)
                        else set()
                    )
                    rej_keys = compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or [])
                    cur_has_cjk = bool(cur_ent is not None and has_cjk(cur_ent.canonical_label))
                    refined_sub = False
                    scope_codes_b = [str(sc) for sc in (attr.get("scopeAttrCodes") or []) if str(sc).strip()]
                    scope_surfs_b = (
                        _collect_scope_attr_surfaces(
                            compiled, branch, field_texts, final_attrs, binding, scope_codes_b, brand_cid, fold_fn=fold_fn
                        )
                        if scope_codes_b and pcfg.get("rejectTextOnlyInScopeAttrSpan")
                        else ()
                    )
                    brand_series_rows_b = compiled.lexicon.brand_scoped_series_surfaces(brand_cid, category=branch_cat)
                    target_nks_b = frozenset(r[0] for r in brand_series_rows_b)
                    desc_scope_spans = (
                        _find_scope_attr_spans_in_norm_text(norm_desc, scope_surfs_b, target_surfaces_norm=target_nks_b)
                        if scope_surfs_b
                        else []
                    )
                    masked_desc_scope_spans = (
                        _find_scope_attr_spans_in_norm_text(norm_masked_desc, scope_surfs_b, target_surfaces_norm=target_nks_b)
                        if (scope_surfs_b and norm_masked_desc)
                        else []
                    )

                    # B2a: Contiguous longer sub-entity match in descriptive text (skipping `<Latin><CJK>` glosses)
                    if cur_in_desc and pcfg.get("preferLongerTextSeriesMatch") and cur_matched_nk:
                        for nk, surf, other_cid in brand_series_rows_b:
                            if other_cid == cur_cid or len(nk) <= len(cur_matched_nk) or nk in rej_keys or nk in excl_surfs:
                                continue
                            other_ent = compiled.lexicon.concepts.get(other_cid)
                            other_lbl = other_ent.canonical_label if other_ent else surf
                            if not cur_has_cjk and has_cjk(other_lbl) and _LATIN_THEN_CJK_RE.fullmatch(other_lbl.strip()):
                                continue
                            if cur_matched_nk not in nk:
                                continue
                            c_pos = nk.find(cur_matched_nk)
                            c_end = c_pos + len(cur_matched_nk)
                            if not _ascii_boundary_ok(nk, c_pos, c_end):
                                continue
                            if not _has_occurrence_outside_spans(norm_desc, nk, desc_scope_spans):
                                continue
                            chk_sub = _parse_slot_value(
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else ""
                            )
                            if chk_sub["status"] != "ok":
                                continue
                            cur_slot["rawValue"] = surf
                            cur_slot["value"] = other_lbl
                            cur_slot["values"] = [other_lbl]
                            cur_slot["parsedValue"] = other_lbl
                            cur_slot["conceptId"] = other_cid
                            cur_slot["span"] = surf
                            refined_sub = True
                            break

                    # B2b: Split parent + sub-entity refinement (e.g. `<Parent> ... <Sub>` -> `<Parent Sub>`)
                    if (
                        not refined_sub
                        and pcfg.get("preferSplitSubSeriesMatch")
                        and norm_masked_desc
                        and cur_parent_nks
                        and (cur_in_desc or cur_slot.get("source") == "structured")
                    ):
                        sub_rej_keys = compiled.lexicon.attr_norm_keys(
                            pcfg.get("splitSubSeriesRejectLexiconAttrs") or pcfg.get("rejectLexiconAttrs") or []
                        )
                        sub_generic_excl = {
                            compiled.lexicon.normalize(str(x), attr_code=code)
                            for x in (pcfg.get("splitSubSeriesGenericExclude") or [])
                            if str(x).strip()
                        }
                        sub_cue_sfxs = [
                            compiled.lexicon.normalize(str(x), attr_code=code)
                            for x in (pcfg.get("splitSubSeriesCueSuffixes") or [])
                            if str(x).strip()
                        ]
                        brand_surfs_norm = {
                            compiled.lexicon.normalize(s)
                            for s in compiled.lexicon.brand_surfaces_for(brand_cid)
                            if len(compiled.lexicon.normalize(s)) >= 3
                        }
                        min_sub_ascii = int(pcfg.get("splitSubSeriesMinAsciiLen") or 4)
                        min_sub_cjk = int(pcfg.get("splitSubSeriesMinCjkLen") or 2)
                        prep_re = re.compile(
                            str(
                                pcfg.get("splitSubSeriesSkipPrefixRegex")
                                or r"^(?:de|du|des|di|da|by|of|for|x|&|\+|and|the|a|an|in|on|at|to|from|par|pour|en|au|aux)\b"
                            ),
                            re.IGNORECASE,
                        )
                        sorted_parent_nks = sorted(cur_parent_nks, key=lambda s: (-len(s), s))
                        for nk, surf, other_cid in brand_series_rows_b:
                            if other_cid == cur_cid:
                                continue
                            other_ent = compiled.lexicon.concepts.get(other_cid)
                            other_lbl = other_ent.canonical_label if other_ent else surf
                            if not cur_has_cjk and has_cjk(other_lbl) and _LATIN_THEN_CJK_RE.fullmatch(other_lbl.strip()):
                                continue
                            nk_base = nk
                            for csfx in sub_cue_sfxs:
                                if csfx and len(nk_base) > len(csfx) and nk_base.endswith(csfx):
                                    nk_base = nk_base[: -len(csfx)].strip()
                            rem = ""
                            matched_parent = ""
                            for p_nk in sorted_parent_nks:
                                if nk_base.startswith(p_nk + " "):
                                    cand_rem = nk_base[len(p_nk) + 1 :].strip()
                                    if cand_rem:
                                        rem = cand_rem
                                        matched_parent = p_nk
                                        break
                            if not rem or rem.isdigit():
                                continue
                            if has_cjk(rem) and not has_cjk(matched_parent):
                                continue
                            if rem.isascii() and len(rem) < min_sub_ascii:
                                continue
                            if (not rem.isascii()) and len(rem) < min_sub_cjk:
                                continue
                            if prep_re.match(rem) or rem in sub_rej_keys or rem in excl_surfs:
                                continue
                            if any(bs in rem for bs in brand_surfs_norm):
                                continue

                            # Verify `rem` appears at strict word boundary in masked description outside own-brand spans
                            rem_hit = False
                            is_generic_rem = rem in sub_generic_excl
                            search_pos = 0
                            while search_pos < len(norm_masked_desc):
                                r_idx = norm_masked_desc.find(rem, search_pos)
                                if r_idx < 0:
                                    break
                                search_pos = r_idx + 1
                                r_end = r_idx + len(rem)
                                if not _ascii_boundary_ok(norm_masked_desc, r_idx, r_end):
                                    continue
                                if _span_invalidly_overlaps_scope((r_idx, r_end), masked_desc_scope_spans):
                                    continue
                                if is_generic_rem:
                                    tail_after = norm_masked_desc[r_end : r_end + 12].lstrip()
                                    if not any(tail_after.startswith(csfx) for csfx in sub_cue_sfxs if csfx):
                                        continue
                                rem_hit = True
                                break
                            if not rem_hit:
                                continue
                            if desc_scope_spans and not _has_occurrence_outside_spans(norm_desc, rem, desc_scope_spans):
                                continue
                            chk_sub = _parse_slot_value(
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else ""
                            )
                            if chk_sub["status"] != "ok":
                                continue
                            cur_slot["rawValue"] = surf
                            cur_slot["value"] = other_lbl
                            cur_slot["values"] = [other_lbl]
                            cur_slot["parsedValue"] = other_lbl
                            cur_slot["conceptId"] = other_cid
                            cur_slot["span"] = surf
                            refined_sub = True
                            break

                    # B3: Structured vs descriptive-text series conflict detection (R6.1 / R3.1 -> unverifiable)
                    if (
                        not refined_sub
                        and pcfg.get("detectSeriesConflictWithText")
                        and cur_slot.get("source") == "structured"
                        and not cur_in_desc
                        and norm_masked_desc
                    ):
                        for nk, surf, other_cid in brand_series_rows_b:
                            if other_cid == cur_cid or compiled.lexicon.are_hierarchically_related(cur_cid, other_cid):
                                continue
                            if len(nk) < 2 or nk in rej_keys or nk in excl_surfs:
                                continue
                            if nk.isascii() and len(nk) < min_ascii_slen:
                                continue
                            if not _has_occurrence_outside_spans(norm_masked_desc, nk, masked_desc_scope_spans):
                                continue
                            if desc_scope_spans and not _has_occurrence_outside_spans(norm_desc, nk, desc_scope_spans):
                                continue
                            other_ent = compiled.lexicon.concepts.get(other_cid)
                            other_lbl = other_ent.canonical_label if other_ent else surf
                            # Skip when `other` is a `<Latin><CJK>` gloss of `cur` or shares a parent/sub-entity prefix
                            if lex_pol_s.get("preferLatinOverCjkGlossMode") or lex_pol_s.get("stripTrailingCjkGlossOnOov"):
                                gloss_o = compiled.lexicon.resolve_latin_cjk_gloss(
                                    code, other_lbl, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol_s
                                )
                                if gloss_o is not None and gloss_o.matched and gloss_o.concept_id == cur_cid:
                                    continue
                            other_nks = {nk}
                            if other_ent is not None:
                                o_cnk = compiled.lexicon.normalize(other_ent.canonical_label, attr_code=code)
                                if o_cnk:
                                    other_nks.add(o_cnk)
                                for osf in other_ent.surfaces:
                                    onk = compiled.lexicon.normalize(osf, attr_code=code)
                                    if onk:
                                        other_nks.add(onk)
                            if any(
                                (cn.startswith(on + " ") or cn.startswith(on + "-") or on.startswith(cn + " ") or on.startswith(cn + "-"))
                                for cn in cur_parent_nks
                                for on in other_nks
                                if len(cn) >= 2 and len(on) >= 2
                            ):
                                continue
                            chk_other = _parse_slot_value(
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else ""
                            )
                            if chk_other["status"] != "ok":
                                continue
                            audit_warnings.append(
                                {
                                    "attr": code,
                                    "reason": "structured_vs_title_series_conflict",
                                    "structuredValue": cur_ent.canonical_label if cur_ent else cur_slot["value"],
                                    "titleValue": other_lbl,
                                }
                            )
                            final_attrs[code] = _make_unverifiable_slot(
                                code,
                                label=str(pcfg.get("unverifiableLabel") or "无法判定"),
                                reason="structured_vs_title_series_conflict",
                                conflicting=[str(cur_ent.canonical_label if cur_ent else cur_slot["value"]), other_lbl],
                                source_field=check_fields[0] if check_fields else "",
                                span=surf,
                            )
                            break

    # Phase C of Post-pass 2.5: deferred identifier fallback scan (after brand/series/measures are settled)
    for attr in deferred_identifier_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg)
            if found_fb:
                fb_val, fb_span, fb_fk = found_fb
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_span,
                    "value": fb_val,
                    "values": [fb_val],
                    "parsedValue": {"code": fb_val},
                    "source": "text",
                    "sourceField": fb_fk,
                    "span": fb_span,
                }

    # Phase D of Post-pass 2.5: deferred post-primary fallback scans (have full brand/series/identifier/material masks)
    for attr in deferred_primary_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg)
            if found_fb:
                fb_val, fb_span, fb_fk = found_fb
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_span,
                    "value": fb_val,
                    "values": [fb_val],
                    "parsedValue": {"category": fb_val, "sourceValue": fb_span} if pcfg.get("canonicalizeToCoarse") else fb_val,
                    "source": "text",
                    "sourceField": fb_fk,
                    "span": fb_span,
                }

    # Post-pass 3 (FINAL HARD GATE): part/local/cross-span context guards + public-lexicon normalization + re-derivation + trailing-slot override
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        ok_ctx, ctx_reason = _check_part_and_local_context(
            code, slot, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
        )
        if not ok_ctx:
            audit_warnings.append({"attr": code, "reason": ctx_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=ctx_reason)
            continue
        ok_xspan, xspan_reason = _check_cross_attr_span_exclusion(slot, attr, final_attrs, field_texts, fold_fn=fold_fn)
        if not ok_xspan:
            audit_warnings.append({"attr": code, "reason": xspan_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=xspan_reason)
            continue
        ok_scope, scope_reason = _check_scope_attr_span_guard(
            code, slot, attr, compiled, branch, field_texts, final_attrs, binding, brand_cid, fold_fn=fold_fn
        )
        if not ok_scope:
            audit_warnings.append({"attr": code, "reason": scope_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _make_missing_slot(code, reason=scope_reason)
            continue
        norm_slot = _normalize_slot_with_lexicon(compiled, branch_cat, attr, slot, brand_cid=brand_cid)
        if norm_slot.get("status") != "ok":
            # If a text/refined value failed lexicon normalization, fall back to a valid structured candidate when available
            cand_fb = candidates.get(code)
            if cand_fb and slot.get("source") != "structured" and cand_fb.get("status") == "ok":
                fb_copy = {k: v for k, v in cand_fb.items() if k != "locked"}
                ok_fb_ctx, _ = _check_part_and_local_context(
                    code, fb_copy, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn
                )
                if ok_fb_ctx:
                    fb_norm = _normalize_slot_with_lexicon(compiled, branch_cat, attr, fb_copy, brand_cid=brand_cid)
                    if fb_norm.get("status") == "ok":
                        audit_warnings.append(
                            {
                                "attr": code,
                                "reason": "lexicon_oov_reverted_to_structured",
                                "rejectedValue": slot.get("value"),
                                "restoredValue": fb_norm.get("value"),
                            }
                        )
                        final_attrs[code] = fb_norm
                        continue
            audit_warnings.append(
                {"attr": code, "reason": norm_slot.get("abstainReason"), "value": slot.get("value")}
            )
        final_attrs[code] = norm_slot

    # Re-run deterministic derivations (e.g. metal -> material / color) after fallback & lexicon normalization
    _run_derivations_and_coarse_canon()
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        slot = final_attrs.get(code)
        if slot and slot.get("status") == "ok" and (
            slot.get("source") == "derived"
            or (
                not slot.get("conceptId")
                and compiled.lexicon is not None
                and not compiled.lexicon.is_open_value_attr(code)
            )
        ):
            final_attrs[code] = _normalize_slot_with_lexicon(compiled, branch_cat, attr, slot, brand_cid=brand_cid)

        # Declarative trailing-slot override (e.g. 2026-12-13 ruling: multicolor in description + single color in trailing color slot)
        ts_cfg = pcfg.get("trailingSlotOverride")
        if isinstance(ts_cfg, dict) and compiled.lexicon is not None:
            cur = final_attrs.get(code)
            cur_cid = cur.get("conceptId") if (cur and cur.get("status") == "ok") else None
            trigger_cids = {str(c).strip() for c in (ts_cfg.get("triggerConceptIds") or []) if str(c).strip()}
            should_check = (cur is None or cur.get("status") != "ok") or (cur_cid in trigger_cids)
            if should_check:
                lex_pol = dict(pcfg.get("lexiconResolvePolicy") or {})
                for tfk in ts_cfg.get("fields") or ["title"]:
                    ftxt = field_texts.get(str(tfk), "")
                    if not ftxt:
                        continue
                    ov = resolve_trailing_slot_override(
                        ftxt,
                        ts_cfg,
                        lambda tok, _c=code, _p=lex_pol: compiled.lexicon.resolve_phrase(
                            _c, tok, category=branch_cat, policy={**_p, "allowSubstringScan": False}
                        ),
                        fold_fn=fold_fn,
                    )
                    if ov is not None:
                        ov_label, ov_tok = ov
                        ov_hit = compiled.lexicon.lookup(code, ov_label, category=branch_cat)
                        final_attrs[code] = {
                            "code": code,
                            "status": "ok",
                            "rawValue": ov_tok,
                            "value": ov_hit.canonical_label if (ov_hit.matched and ov_hit.canonical_label) else ov_label,
                            "values": [ov_hit.canonical_label if (ov_hit.matched and ov_hit.canonical_label) else ov_label],
                            "conceptId": ov_hit.concept_id if ov_hit.matched else None,
                            "parsedValue": {"trailingSlotOverride": True, "token": ov_tok},
                            "source": "text",
                            "sourceField": str(tfk),
                            "span": ov_tok,
                        }
                        break

    return {
        "attributes": final_attrs,
        "calls9bText": calls_9b_text,
        "textSkipped": calls_9b_text == 0,
        "spanStats": span_stats,
        "trace": {
            "terminal": False,
            "structuredLocked": locked_codes,
            "structuredCandidates": sorted(candidates.keys()),
            "unconsumedText": unconsumed,
            "llm9b": llm_trace,
            "auditWarnings": audit_warnings,
        },
    }
