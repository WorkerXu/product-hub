"""Domain-agnostic V4 structured-read + single-pass 9B pure-text joint extractor + CPU auditor.

Zero hardcoded product categories, brands, materials, or style terms. Every field
contract, unit table, refinement family, negative-evidence rule, and coarse-category
derivation dictionary is supplied by the compiled V4 profile.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from product_intel.model_client import ModelClient, ModelTruncationError
from product_intel.parsers import normalize_alias_key
from product_intel.v4_compiled_rules import (
    CompiledAttrParse,
    CompiledDelimitedListConfig,
    CompiledFallbackScan,
    CompiledMaskConfig,
    compile_lexicon_policy,
)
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
from product_intel.v4_visual_admission import VisualTextEvidence


_BRAND_RESOLVE_POLICY = compile_lexicon_policy(
    {"enablePhraseResolution": True, "subSplitRegex": r"[/／|｜]+", "allowSubstringScan": False}
)
_SCOPE_PART_SPLIT_RE = re.compile(r"[/／|｜()（）【】\[\]]+")
_SCOPE_TOK_SPLIT_RE = re.compile(r"[\s/\-·&|]+")
_LEAD_TAG_RE = re.compile(r"^[\[\(][^\]\)]{1,16}[\]\)]\s*")
_EXPLAINED_SPLIT_RE = re.compile(r"[\s/|｜,，、;；]+")
_SPAN_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")
_NEXT_SPACE_TOK_RE = re.compile(r"^\s+([A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*)(?=$|\s|[^A-Za-z0-9\-_./])")
_PREV_SPACE_TOK_RE = re.compile(r"(?:^|[^A-Za-z0-9\-_./])([A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)*)\s+$")
_STANDALONE_TOK_SPLIT_RE = re.compile(r"[\s,，;；()（）\[\]【】]+")
_TAIL_TOK_SPLIT_RE = re.compile(r"[\s,，;；/／、()（）\[\]【】+＋:：]+")
_DIGIT_RE = re.compile(r"\d")
_ALPHA_RE = re.compile(r"[A-Za-z]")
_CODE_EXT_CONT_RE = re.compile(r"^((?:[-_./][A-Za-z0-9]+)+)(?![A-Za-z0-9])")


def _mask_literal_ci(
    masked: str,
    needle: str,
    *,
    ascii_word: bool = False,
    skip_pre_res: tuple[re.Pattern[str], ...] = (),
) -> str:
    """Case-insensitive literal masking with spaces (zero dynamic regex compilation)."""
    if not masked or not needle:
        return masked
    m_low = masked.lower()
    n_low = needle.lower()
    if len(m_low) != len(masked) or len(n_low) != len(needle):
        pat = (
            rf"(?<![A-Za-z0-9]){re.escape(needle)}(?![A-Za-z0-9])"
            if ascii_word
            else re.escape(needle)
        )
        if skip_pre_res:
            def _cond_fb(m_obj: re.Match[str]) -> str:
                pre = masked[max(0, m_obj.start() - 10) : m_obj.start()]
                if any(rx.search(pre) for rx in skip_pre_res):
                    return m_obj.group(0)
                return " " * len(m_obj.group(0))
            return re.sub(pat, _cond_fb, masked, flags=re.IGNORECASE)
        return re.sub(pat, lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)

    first = m_low.find(n_low)
    if first < 0:
        return masked
    n_len = len(n_low)
    m_len = len(masked)
    out: list[str] = []
    last = 0
    pos = first
    while pos >= 0:
        end = pos + n_len
        ok = True
        if ascii_word:
            if pos > 0 and masked[pos - 1].isascii() and masked[pos - 1].isalnum():
                ok = False
            elif end < m_len and masked[end].isascii() and masked[end].isalnum():
                ok = False
        if ok and skip_pre_res:
            pre = masked[max(0, pos - 10) : pos]
            if any(rx.search(pre) for rx in skip_pre_res):
                ok = False
        if ok:
            if pos > last:
                out.append(masked[last:pos])
            out.append(" " * n_len)
            last = end
            pos = m_low.find(n_low, end)
        else:
            pos = m_low.find(n_low, pos + 1)
    if last == 0:
        return masked
    if last < m_len:
        out.append(masked[last:])
    return "".join(out)


def _matches_prefix_or_suffix_short_num(val_norm: str, other_norm: str) -> bool:
    """Fast equivalent of `re.fullmatch(rf'{re.escape(on)}\\d{{1,2}}', val) or ...`."""
    olen = len(other_norm)
    diff = len(val_norm) - olen
    if diff != 1 and diff != 2:
        return False
    if val_norm.startswith(other_norm):
        tail = val_norm[olen:]
        if tail.isascii() and tail.isdigit():
            return True
    if val_norm.endswith(other_norm):
        head = val_norm[:diff]
        if head.isascii() and head.isdigit():
            return True
    return False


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
    if compiled.compiled_route is not None:
        return compiled.compiled_route.fold_fn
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
                policy=_BRAND_RESOLVE_POLICY,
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
    desc_fields: set[str] | frozenset[str],
    fold_fn: Any = None,
    *,
    compiled_parse: CompiledAttrParse | None = None,
    folded_all_listing: str | None = None,
) -> tuple[bool, str | None]:
    """Enforce declarative record-level, part-context, and local-context exclusion guards (R2.1/R2.2/R5.1)."""
    if slot.get("status") != "ok":
        return True, None
    if compiled_parse is not None and not compiled_parse.has_part_or_local_checks:
        return True, None
    pcfg = attr.get("parseConfig") or {}

    # 1. Record-level exclusion (e.g. a record type lacking this physical part)
    if compiled_parse is not None:
        if compiled_parse.exclude_record_patterns:
            folded_all = folded_all_listing if folded_all_listing is not None else (fold_fn(all_listing_text) if fold_fn is not None else all_listing_text)
            for erx in compiled_parse.exclude_record_patterns:
                if erx.search(folded_all):
                    return False, "excluded_by_record_pattern"
    else:
        excl_rec = pcfg.get("excludeRecordPatterns") or []
        if excl_rec:
            folded_all = folded_all_listing if folded_all_listing is not None else (fold_fn(all_listing_text) if fold_fn is not None else all_listing_text)
            for ep in excl_rec:
                if ep and re.search(str(ep), folded_all, flags=re.IGNORECASE):
                    return False, "excluded_by_record_pattern"

    source = str(slot.get("source") or "")
    src_field = str(slot.get("sourceField") or "")
    span = str(slot.get("span") or slot.get("value") or "")
    folded_span = fold_fn(nfkc_clean(span)) if fold_fn is not None else nfkc_clean(span)
    folded_field_name = fold_fn(src_field) if fold_fn is not None else src_field

    # 1b. Source-field exclusion (prevent declared source field names from leaking into unrelated slots)
    if compiled_parse is not None:
        if compiled_parse.exclude_source_field_patterns and folded_field_name:
            if any(rx.search(folded_field_name) for rx in compiled_parse.exclude_source_field_patterns):
                return False, "excluded_source_field"
    else:
        excl_src_pats = [str(p) for p in (pcfg.get("excludeSourceFieldPatterns") or []) if str(p).strip()]
        if excl_src_pats and folded_field_name:
            if any(re.search(ep, folded_field_name, flags=re.IGNORECASE) for ep in excl_src_pats):
                return False, "excluded_source_field"

    # 2. Part-isolation guard (e.g. part-specific material/color must have part-specific field or local text cue)
    req_part_res = (
        compiled_parse.require_part_context_patterns
        if compiled_parse is not None
        else tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("requirePartContextPatterns") or []) if str(p).strip())
    )
    if req_part_res:
        if compiled_parse is not None:
            part_field_res = compiled_parse.require_part_field_patterns or req_part_res
            hint_fields: Any = compiled_parse.hint_fields_set
            nested_aliases: Any = compiled_parse.nested_key_aliases_norm
            win_p = compiled_parse.part_context_win
        else:
            part_field_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("requirePartFieldPatterns") or []) if str(p).strip()) or req_part_res
            hint_fields = {str(h).strip() for h in (pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or []) if str(h).strip()}
            nested_aliases = {normalize_alias_key(str(a)) for a in (pcfg.get("nestedKeyAliases") or []) if str(a).strip()}
            win_p = int(pcfg.get("partContextWindowChars") or 16)

        field_ok = False
        if src_field:
            if src_field in hint_fields and src_field not in desc_fields:
                field_ok = True
            elif "." in src_field and normalize_alias_key(src_field.rsplit(".", 1)[-1]) in nested_aliases:
                field_ok = True
            elif any(rx.search(folded_field_name) for rx in part_field_res):
                field_ok = True
        if not field_ok:
            # Must have part context in span or within window around span in matched field
            span_ok = any(rx.search(folded_span) for rx in req_part_res)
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
                    w_txt = ftxt[max(0, idx - win_p) : min(len(ftxt), idx + len(s_low) + win_p)]
                    if any(rx.search(w_txt) for rx in req_part_res):
                        span_ok = True
                        break
            if not span_ok:
                return False, "missing_part_context"

    # 3. Local-context exclusion (e.g. secondary-part or adjacent qualifier must not leak into target slot)
    if compiled_parse is not None:
        has_local = compiled_parse.has_local_exclude_rules
        check_all_src = compiled_parse.check_local_exclude_all_sources
    else:
        has_local = bool(
            (pcfg.get("excludeLocalContextPatterns") or [])
            or (pcfg.get("excludeLocalPrefixPatterns") or [])
            or (pcfg.get("excludeLocalSuffixPatterns") or [])
            or (pcfg.get("excludeSpanPatterns") or [])
            or (pcfg.get("conditionalLocalExcludes") or [])
        )
        check_all_src = bool(pcfg.get("checkLocalExcludeAllSources", False))

    if has_local and (
        check_all_src
        or (source == "text" and (not src_field or src_field in desc_fields or src_field == "text"))
    ):
        if compiled_parse is not None:
            win = compiled_parse.local_context_win
            pre_win = compiled_parse.local_prefix_win
            suf_win = compiled_parse.local_suffix_win
            excl_res = compiled_parse.exclude_local_context_patterns
            pre_res = compiled_parse.exclude_local_prefix_patterns
            suf_res = compiled_parse.exclude_local_suffix_patterns
            span_res = compiled_parse.exclude_span_patterns
            bypass_res = compiled_parse.bypass_local_exclude_if_span_patterns
            active_cond_rules = [
                (cr.prefix_res, cr.suffix_res, cr.prefix_win, cr.suffix_win)
                for cr in compiled_parse.conditional_local_excludes
                if not cr.span_res or any(rx.search(folded_span) for rx in cr.span_res)
            ]
        else:
            win = int(pcfg.get("localContextWindowChars") or 8)
            pre_win = int(pcfg.get("localPrefixWindowChars") or 6)
            suf_win = int(pcfg.get("localSuffixWindowChars") or 8)
            excl_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("excludeLocalContextPatterns") or []) if str(p).strip())
            pre_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("excludeLocalPrefixPatterns") or []) if str(p).strip())
            suf_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("excludeLocalSuffixPatterns") or []) if str(p).strip())
            span_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("excludeSpanPatterns") or []) if str(p).strip())
            bypass_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("bypassLocalExcludeIfSpanPatterns") or []) if str(p).strip())
            active_cond_rules = []
            for cond in pcfg.get("conditionalLocalExcludes") or []:
                if not isinstance(cond, dict):
                    continue
                sp_pats = [str(p) for p in (cond.get("spanPatterns") or []) if str(p).strip()]
                if sp_pats and not any(re.search(sp, folded_span, flags=re.IGNORECASE) for sp in sp_pats):
                    continue
                c_pre = tuple(re.compile(str(p), re.IGNORECASE) for p in (cond.get("prefixPatterns") or []) if str(p).strip())
                c_suf = tuple(re.compile(str(p), re.IGNORECASE) for p in (cond.get("suffixPatterns") or []) if str(p).strip())
                if c_pre or c_suf:
                    active_cond_rules.append(
                        (
                            c_pre,
                            c_suf,
                            int(cond.get("prefixWindowChars") or pre_win),
                            int(cond.get("suffixWindowChars") or suf_win),
                        )
                    )

        if any(rx.search(folded_span) for rx in span_res):
            return False, "excluded_local_context"

        span_bypasses_local = bool(bypass_res and any(rx.search(folded_span) for rx in bypass_res))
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
                        if excl_res:
                            fw = ftxt[max(0, st_i - win) : min(len(ftxt), en_i + win)]
                            if any(rx.search(fw) for rx in excl_res):
                                return True
                        if pre_res:
                            bw = ftxt[max(0, st_i - pre_win) : st_i]
                            if any(rx.search(bw) for rx in pre_res):
                                return True
                        if suf_res:
                            aw = ftxt[en_i : min(len(ftxt), en_i + suf_win)]
                            if any(rx.search(aw) for rx in suf_res):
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
        for part in _SCOPE_PART_SPLIT_RE.split(clean):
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
            for bs_norm in lex.brand_surfaces_norm_for(brand_cid):
                # Already R9.1-normalized (+ hyphen/middle-dot variants); add directly below
                pass

    normed: list[str] = []
    seen: set[str] = set()
    if brand_cid and lex is not None and "brand" in scope_codes:
        for bn in lex.brand_surfaces_norm_for(brand_cid):
            if bn not in seen:
                seen.add(bn)
                normed.append(bn)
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
    m_lead_tag = _LEAD_TAG_RE.match(norm_text[pos:])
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
        for tok in _SCOPE_TOK_SPLIT_RE.split(bs):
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
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> tuple[bool, str | None]:
    """Declarative cross-attribute span containment guard (prevents compound slot spans leaking into sibling slots)."""
    if slot.get("status") != "ok":
        return True, None
    if compiled_parse is not None:
        ccfg = compiled_parse.cross_attr_exclusion
        if ccfg is None:
            return True, None
        target_code = ccfg.target_code
        only_non_derived = ccfg.only_when_target_non_derived
    else:
        pcfg = attr.get("parseConfig") or {}
        cfg = pcfg.get("excludeIfContainedInAttrSpan")
        if not isinstance(cfg, dict):
            return True, None
        target_code = str(cfg.get("attr") or "").strip()
        if not target_code:
            return True, None
        only_non_derived = bool(cfg.get("onlyWhenTargetIsNonDerived", True))
        ccfg = None

    target_slot = final_attrs.get(target_code)
    if not target_slot or target_slot.get("status") != "ok":
        return True, None
    if only_non_derived and target_slot.get("source") == "derived":
        return True, None

    s_span_raw = str(slot.get("span") or slot.get("value") or "").strip()
    t_span_raw = str(target_slot.get("span") or target_slot.get("value") or "").strip()
    if not s_span_raw or not t_span_raw:
        return True, None
    s_span = fold_fn(nfkc_clean(s_span_raw)) if fold_fn is not None else nfkc_clean(s_span_raw)
    t_span = fold_fn(nfkc_clean(t_span_raw)) if fold_fn is not None else nfkc_clean(t_span_raw)

    if ccfg is not None:
        if ccfg.skip_span_res and any(rx.search(s_span) for rx in ccfg.skip_span_res):
            return True, None
        if ccfg.excl_target_span_res and any(rx.search(t_span) for rx in ccfg.excl_target_span_res):
            return True, None
    else:
        cfg = (attr.get("parseConfig") or {}).get("excludeIfContainedInAttrSpan") or {}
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
    t_src_field = str(target_slot.get("sourceField") or "")
    if ccfg is not None:
        t_pat_hit = bool(ccfg.req_target_span_res and any(rx.search(t_span) for rx in ccfg.req_target_span_res))
        t_cid_hit = bool(ccfg.or_target_cids and str(target_slot.get("conceptId") or "") in ccfg.or_target_cids)
        t_field_hit = bool(ccfg.or_target_field_res and t_src_field and any(rx.search(t_src_field) for rx in ccfg.or_target_field_res))
    else:
        cfg = (attr.get("parseConfig") or {}).get("excludeIfContainedInAttrSpan") or {}
        req_t_pats = [str(p) for p in (cfg.get("requireTargetSpanPatterns") or []) if str(p).strip()]
        t_pat_hit = bool(req_t_pats and any(re.search(tp, t_span, flags=re.IGNORECASE) for tp in req_t_pats))
        t_cids = {str(c).strip() for c in (cfg.get("orTargetConceptIds") or []) if str(c).strip()}
        t_cid_hit = bool(t_cids and str(target_slot.get("conceptId") or "") in t_cids)
        t_field_pats = [str(p) for p in (cfg.get("orTargetFieldPatterns") or []) if str(p).strip()]
        t_field_hit = bool(t_field_pats and t_src_field and any(re.search(fp, t_src_field, flags=re.IGNORECASE) for fp in t_field_pats))

    if not (strict_super or t_pat_hit or t_cid_hit or t_field_hit):
        return True, None

    s_src_field = str(slot.get("sourceField") or "")
    if s_src_field and s_src_field in field_texts:
        ftxt = fold_fn(nfkc_clean(field_texts[s_src_field])) if fold_fn is not None else nfkc_clean(field_texts[s_src_field])
        rem_ftxt = _mask_literal_ci(ftxt, t_span)
        if s_loose in normalize_loose(rem_ftxt):
            return True, None
        return False, "contained_in_other_attr_span"

    return False, "contained_in_other_attr_span"


def _recover_verbatim_span_in_field(
    needle: str,
    source_field: str,
    field_texts: dict[str, str],
    lex: Any,
    *,
    attr_code: str,
) -> tuple[str, list[int] | None]:
    """Recover exact original unfolded verbatim substring & codepoint span `[start, end]` from `field_texts[source_field]`."""
    raw_ft = field_texts.get(source_field, "") if source_field else ""
    clean_needle = str(needle or "").strip()
    if not clean_needle or not raw_ft:
        return clean_needle, None
    pos = raw_ft.find(clean_needle)
    if pos >= 0:
        return raw_ft[pos : pos + len(clean_needle)], [pos, pos + len(clean_needle)]
    low_ft = raw_ft.lower()
    low_nd = clean_needle.lower()
    if len(low_ft) == len(raw_ft) and len(low_nd) == len(clean_needle):
        pos_ci = low_ft.find(low_nd)
        if pos_ci >= 0:
            return raw_ft[pos_ci : pos_ci + len(clean_needle)], [pos_ci, pos_ci + len(clean_needle)]
    if lex is not None:
        norm_nd = lex.normalize(clean_needle, attr_code=attr_code)
        if norm_nd:
            norm_ft, span_map = lex.normalize_with_spans(raw_ft, attr_code=attr_code)
            if norm_ft and span_map:
                npos = norm_ft.find(norm_nd)
                if npos >= 0 and (npos + len(norm_nd)) <= len(span_map):
                    o_start = span_map[npos][0]
                    o_end = span_map[npos + len(norm_nd) - 1][1]
                    return raw_ft[o_start:o_end], [o_start, o_end]
    return clean_needle, None


def _normalize_slot_with_lexicon(
    compiled: CompiledV4Profile,
    branch_cat: str,
    attr: dict[str, Any],
    slot: dict[str, Any],
    *,
    brand_cid: str | None = None,
    compiled_parse: CompiledAttrParse | None = None,
    oov_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Normalize and gate an extracted slot strictly against the configured public lexicon."""
    lex = compiled.lexicon
    if lex is None or slot.get("status") != "ok":
        return slot
    code = str(attr["code"])
    pcfg = attr.get("parseConfig") or {}
    lex_pol: Any = compiled_parse.lexicon_policy if compiled_parse is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
    multi = bool(attr.get("multiValue"))

    # 1. Open-value attributes validated against open_value_rules.json
    if lex.is_open_value_attr(code):
        raw_v = slot.get("value")
        if raw_v is None or not isinstance(raw_v, str):
            return _make_missing_slot(code, reason="invalid_open_type")
        if compiled_parse is not None:
            ok, _cleaned, reason = lex.validate_open_value(
                code,
                raw_v,
                strip_prefix_re=compiled_parse.open_strip_prefix_re,
                strip_trailing_token_re=compiled_parse.open_strip_trailing_token_re,
            )
            rej_keys = compiled_parse.reject_lexicon_concept_attrs_keys
        else:
            ok, _cleaned, reason = lex.validate_open_value(
                code,
                raw_v,
                strip_prefix_regex=pcfg.get("openStripPrefixRegex"),
                strip_trailing_token_regex=pcfg.get("openStripTrailingTokenRegex"),
            )
            rej_attrs = pcfg.get("rejectLexiconConceptAttrs") or []
            rej_keys = lex.attr_norm_keys(rej_attrs) if rej_attrs else frozenset()
        if not ok:
            return _make_missing_slot(code, reason=f"invalid_open_value:{reason}")
        if rej_keys:
            nk = lex.normalize(raw_v, attr_code=code)
            if nk in rej_keys:
                return _make_missing_slot(code, reason="open_value_matches_concept_word")
        return slot

    # 2. Multi-value closed attributes (e.g. functions)
    if multi:
        vals_in = slot.get("values") if isinstance(slot.get("values"), list) else []
        canon_vals: list[str] = []
        cid_list: list[str] = []
        seen_cids: set[str] = set()
        seen_oov_atoms: set[str] = set()
        for item in vals_in:
            h = lex.resolve_phrase(code, item, category=branch_cat, policy=lex_pol)
            if h.matched and h.concept_id and h.canonical_label:
                if h.concept_id not in seen_cids:
                    seen_cids.add(h.concept_id)
                    cid_list.append(h.concept_id)
                    canon_vals.append(h.canonical_label)
                continue
            scan_hits = lex.scan_multi_concepts(code, str(item), category=branch_cat, policy=lex_pol)
            if scan_hits:
                for sh in scan_hits:
                    if sh.concept_id and sh.canonical_label and sh.concept_id not in seen_cids:
                        seen_cids.add(sh.concept_id)
                        cid_list.append(sh.concept_id)
                        canon_vals.append(sh.canonical_label)
            elif oov_out is not None:
                raw_atom = str(item or "").strip()
                if raw_atom and raw_atom not in seen_oov_atoms:
                    seen_oov_atoms.add(raw_atom)
                    oov_out.append(
                        {
                            "attrCode": code,
                            "rawValue": raw_atom,
                            "spanHint": raw_atom,
                            "missReason": f"lexicon_{h.reason}",
                            "isMultiAtom": True,
                        }
                    )
        # Also inspect slot["rawValue"] for OOV atoms already filtered out during _parse_slot_value
        if oov_out is not None and isinstance(slot.get("rawValue"), list):
            for raw_it in slot["rawValue"]:
                raw_atom = str(raw_it or "").strip()
                if not raw_atom or raw_atom in seen_oov_atoms:
                    continue
                if is_unknown_value(
                    raw_atom,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                    compiled_parse=compiled_parse,
                ) or is_explicit_other(raw_atom, compiled.explicit_other_tokens):
                    continue
                rh = lex.resolve_phrase(code, raw_atom, category=branch_cat, policy=lex_pol)
                if rh.matched and rh.concept_id:
                    continue
                if lex.scan_multi_concepts(code, raw_atom, category=branch_cat, policy=lex_pol):
                    continue
                seen_oov_atoms.add(raw_atom)
                oov_out.append(
                    {
                        "attrCode": code,
                        "rawValue": raw_atom,
                        "spanHint": raw_atom,
                        "missReason": f"lexicon_{rh.reason}",
                        "isMultiAtom": True,
                    }
                )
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

    fold_fn = _fold_fn_for(compiled)

    # R6.5: Brand logo marks & generic pattern words are NOT series (pure CPU, lexicon-driven, never OOV)
    if code == "series" and lex.has_r65:
        for cand_s in (val_str, slot.get("rawValue"), slot.get("span")):
            if isinstance(cand_s, str) and cand_s.strip():
                is_non_ser, r65_reason = lex.is_r65_non_series(
                    cand_s,
                    brand_concept_id=brand_cid,
                    parse_cfg=pcfg,
                    compiled_parse=compiled_parse,
                    unknown_sentinels=compiled.unknown_sentinels,
                    fold_fn=fold_fn,
                )
                if is_non_ser:
                    return _make_missing_slot(code, reason=r65_reason)

    rej_lex_keys = (
        compiled_parse.reject_lexicon_attrs_keys
        if compiled_parse is not None
        else (lex.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or []) if pcfg.get("rejectLexiconAttrs") else frozenset())
    )
    if rej_lex_keys:
        # Reject pure category/style/brand words ONLY if they are not an exact valid concept for THIS attr+brand
        direct_self = lex.lookup(code, val_str, category=branch_cat, brand_concept_id=brand_cid)
        if not direct_self.matched:
            nk_val = lex.normalize(val_str, attr_code=code)
            if nk_val in rej_lex_keys:
                return _make_missing_slot(code, reason="rejected_lexicon_attr_word")

    if compiled_parse is not None:
        cpol = compiled_parse.lexicon_policy
        preserve_surface = cpol.preserve_matched_surface
        prefer_brand_stripped = cpol.prefer_brand_stripped_lexicon_hit
        try_raw_fb = cpol.try_raw_value_fallback
        try_span_fb = cpol.try_span_fallback
        strict_first_comp = cpol.strict_first_item_on_composite
        prefer_longer_enc = cpol.prefer_longer_enclosing_surface
        prefer_span_first_comp = cpol.prefer_span_first_listed_on_composite
    else:
        preserve_surface = bool(lex_pol.get("preserveMatchedSurface", False))
        prefer_brand_stripped = bool(lex_pol.get("preferBrandStrippedLexiconHit", True))
        try_raw_fb = bool(lex_pol.get("tryRawValueFallback", True))
        try_span_fb = bool(lex_pol.get("trySpanFallback", True))
        strict_first_comp = bool(lex_pol.get("strictFirstItemOnComposite", False))
        prefer_longer_enc = bool(lex_pol.get("preferLongerEnclosingSurface", False))
        prefer_span_first_comp = bool(lex_pol.get("preferSpanFirstListedOnComposite", False))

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
                pcfg,
                parent_values=b_surfaces,
                unknown_sentinels=compiled.unknown_sentinels,
                fold_fn=lex.fold_trad_to_simp,
                compiled_parse=compiled_parse,
                strip_latin_parent_prefix_override=True,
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
                if stripped_hit.matched and (not hit.matched or prefer_brand_stripped):
                    hit = stripped_hit

    hit_overridden_from_span = False
    # Also try rawValue / span if primary value failed (e.g. bilingual brand typo or stripped descriptive phrase)
    if not hit.matched and try_raw_fb:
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
    if not hit.matched and try_span_fb:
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
                and strict_first_comp
                and sp_hit.reason == "composite_first_item_oov"
            ):
                if oov_out is not None:
                    oov_out.append(
                        {
                            "attrCode": code,
                            "rawValue": sp_v,
                            "spanHint": sp_v,
                            "missReason": "lexicon_composite_first_item_oov",
                            "isMultiAtom": False,
                        }
                    )
                return _make_missing_slot(code, reason="lexicon_composite_first_item_oov")
            if sp_hit.matched and sp_hit.concept_id and sp_hit.canonical_label:
                if lex.is_descendant(sp_hit.concept_id, hit.concept_id):
                    hit = sp_hit
                    hit_overridden_from_span = True
                elif (
                    prefer_longer_enc
                    and sp_hit.concept_id != hit.concept_id
                ):
                    val_nk = lex.normalize(hit.matched_surface or val_str, attr_code=code)
                    sp_nk = lex.normalize(sp_hit.matched_surface or sp_folded, attr_code=code)
                    if val_nk and sp_nk and len(sp_nk) > len(val_nk) and val_nk in sp_nk:
                        hit = sp_hit
                        hit_overridden_from_span = True
                if (
                    not hit_overridden_from_span
                    and prefer_span_first_comp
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

    if oov_out is not None:
        raw_orig = slot.get("rawValue")
        raw_str = str(raw_orig).strip() if isinstance(raw_orig, str) and raw_orig.strip() else val_str
        sp_hint = str(slot.get("span") or "").strip() or raw_str
        oov_out.append(
            {
                "attrCode": code,
                "rawValue": raw_str,
                "spanHint": sp_hint,
                "missReason": f"lexicon_{hit.reason}",
                "isMultiAtom": False,
            }
        )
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
    compiled_parse: CompiledAttrParse | None = None,
) -> str:
    """Hierarchy-aware refinement check using public lexicon DAG when available, falling back to config rules."""
    lex = compiled.lexicon
    if lex is not None and not lex.is_open_value_attr(attr_code):
        lex_pol: Any = compiled_parse.lexicon_policy if compiled_parse is not None else dict(parse_cfg.get("lexiconResolvePolicy") or {})
        has_gloss = (
            bool(compiled_parse.lexicon_policy.prefer_latin_over_cjk_gloss_mode or compiled_parse.lexicon_policy.strip_trailing_cjk_gloss_on_oov)
            if compiled_parse is not None
            else bool(lex_pol.get("preferLatinOverCjkGlossMode") or lex_pol.get("stripTrailingCjkGlossOnOov"))
        )

        def _resolve_one(raw_v: str) -> Any:
            if has_gloss:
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
            if check_refinement_relation(structured_val, text_val, parse_cfg, compiled_parse=compiled_parse) == "refines":
                return "refines"
            return "conflict"
        if hs.matched and hs.concept_id and not ht.matched and parse_cfg.get("conflictMarksUnverifiable"):
            # An OOV text fragment does not prove conflict with a verified lexicon concept
            return "same"
    return check_refinement_relation(structured_val, text_val, parse_cfg, compiled_parse=compiled_parse)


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
    compiled_parse: CompiledAttrParse | None = None,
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
            compiled_parse=compiled_parse,
        )
        if compiled.lexicon is not None and raw_val is not None:
            # Also scan narrative/joined multi-value text via public lexicon so no standard concepts are dropped
            lex_pol: Any = compiled_parse.lexicon_policy if compiled_parse is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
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
        compiled_parse=compiled_parse,
    ):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": "unknown_sentinel"}

    if is_explicit_other(raw_val, compiled.explicit_other_tokens):
        return {"status": "explicit_other", "value": None, "values": [], "parsedValue": None, "warning": "explicit_other"}

    measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
    if measure_kind in ("scalar", "multi_axis") or vtype == "numeric":
        res = parse_decimal_measure(raw_val, pcfg, implied_unit=implied_unit, compiled_parse=compiled_parse)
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
            compiled_parse=compiled_parse,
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
        res = parse_identifier_value(raw_val, pcfg, from_structured=from_structured, compiled_parse=compiled_parse)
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
    use_lex_sfxs = False
    if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
        raw_clean = nfkc_clean(raw_val)
        folded_raw = fold_fn(raw_clean) if fold_fn is not None else raw_clean
        direct_hit = compiled.lexicon.lookup(code, folded_raw, category=branch_cat or None, brand_concept_id=brand_cid)
        if direct_hit.matched:
            protected_norms = frozenset({normalize_alias_key(folded_raw), normalize_alias_key(raw_clean)})
        if compiled_parse is not None:
            use_lex_sfxs = True
        else:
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
        compiled_parse=compiled_parse,
        use_lexicon_suffixes=use_lex_sfxs,
    )
    # A dedicated key is itself the negative-evidence context. A bare
    # negative in descriptive text still needs the normal span checks.
    if (compiled.visual_contract and from_structured and compiled_parse
            and res.get("warning") == "unbacked_negative_value"
            and normalize_alias_key(str(raw_val)) in compiled_parse.allow_negative_values
            and compiled.lexicon.lookup(code, raw_val, category=branch_cat).matched):
        res = {"status": "ok", "value": nfkc_clean(raw_val)}
    if res["status"] != "ok" or not res.get("value"):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}
    if is_unknown_value(
        res["value"],
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        attr_parse_cfg=pcfg,
        compiled_parse=compiled_parse,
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
    compiled_ap = branch.compiled_attr_parse
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cp = compiled_ap.get(code)
        struct_mode = str(pcfg.get("structuredMode") or "lock").strip().lower()
        if struct_mode == "none":
            continue

        # 1. Check dataset compositeAxisContracts (e.g. separate numeric axis columns with declared impliedUnit)
        if isinstance(raw_item, dict) and code in comp_axis_contracts:
            acontract = comp_axis_contracts[code]
            allowed_branches = acontract.get("branchCategories") or []
            if not allowed_branches or branch_cat in allowed_branches:
                axis_res = parse_composite_axis_columns(raw_item, acontract, pcfg, compiled_parse=cp)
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
        hint_fields: Any = cp.hint_fields if cp is not None else list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
        found_raw: Any = None
        found_field: str = ""
        found_parsed: dict[str, Any] | None = None

        if isinstance(raw_item, dict):
            for hf in hint_fields:
                fk = hf if cp is not None else str(hf).strip()
                if not fk or fk not in raw_item:
                    continue
                val = raw_item.get(fk)
                if is_unknown_value(
                    val,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                    compiled_parse=cp,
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
                    compiled_parse=cp,
                )
                if parsed["status"] in ("ok", "unverifiable"):
                    found_raw = val
                    found_field = fk
                    found_parsed = parsed
                    break

        # 3. Check nestedKeyAliases in flattened nested maps / labeled text fields
        if found_raw is None:
            if cp is not None:
                alias_norms: Any = cp.nested_key_aliases_norm
            else:
                alias_norms = [normalize_alias_key(str(a)) for a in (pcfg.get("nestedKeyAliases") or []) if str(a).strip()]
            for alias_nk in alias_norms:
                hit = nested_lookup.get(alias_nk)
                if hit is None:
                    continue
                fk, fv = hit
                if is_unknown_value(
                    fv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                    compiled_parse=cp,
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
                    compiled_parse=cp,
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
        coarse_flag = is_scalar_str and is_coarse_value(val_out, pcfg, compiled_parse=cp)
        secondary_struct_set: Any = (
            cp.secondary_structured_values
            if cp is not None
            else {
                normalize_alias_key(str(x))
                for x in (pcfg.get("secondaryStructuredValues") or [])
                if str(x).strip()
            }
        )
        is_secondary_struct = False
        if is_scalar_str and secondary_struct_set:
            if normalize_alias_key(val_out) in secondary_struct_set:
                is_secondary_struct = True
        if is_scalar_str and compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
            lex_pol: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
            lhit = compiled.lexicon.resolve_phrase(code, val_out, category=branch_cat, policy=lex_pol)
            if lhit.matched and lhit.concept_id:
                if lhit.canonical_label:
                    if not coarse_flag and is_coarse_value(lhit.canonical_label, pcfg, compiled_parse=cp):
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
        cp = compiled_ap.get(code)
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
                compiled_parse=cp,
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
            cp = compiled_ap.get(code)
            hint_fields_r: Any = cp.hint_fields if cp is not None else list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
            for hf in hint_fields_r:
                fk = hf if cp is not None else str(hf).strip()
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
                    compiled_parse=cp,
                ) or is_explicit_other(rv, compiled.explicit_other_tokens):
                    field_reject_counts[fk] = field_reject_counts.get(fk, 0) + 1
                    continue
                chk = _parse_slot_value(
                    attr, rv, compiled, span=nfkc_clean(rv), source_field=fk, from_structured=True, compiled_parse=cp
                )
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
            for part in _EXPLAINED_SPLIT_RE.split(span_str):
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


_SCHEMA_SLOT_MULTI: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_field": {"type": "string"},
        "span": {"type": "string"},
        "values": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["source_field", "span", "values"],
    "additionalProperties": False,
}

_SCHEMA_SLOT_SINGLE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source_field": {"type": "string"},
        "span": {"type": "string"},
        "value": {"type": ["string", "null"]},
    },
    "required": ["source_field", "span", "value"],
    "additionalProperties": False,
}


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
        props[code] = _SCHEMA_SLOT_MULTI if multi else _SCHEMA_SLOT_SINGLE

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
    from .llm_replay import register_precanonical_schema

    if len(branch.prompt_cache) < 256:
        register_precanonical_schema(schema)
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
    compiled_parse: CompiledAttrParse | None = None,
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
            if pcfg.get("requireUnit", True) and not text_has_declared_unit(span_f, pcfg, compiled_parse=compiled_parse):
                return False
            # Ensure the numbers parsed from span exist (prevents citing an unrelated span)
            span_digits = _SPAN_DIGITS_RE.findall(nfkc_clean(span_f))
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
        lex_pol: Any = compiled_parse.lexicon_policy if compiled_parse is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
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
    if isinstance(val_map, dict) and val_map:
        norm_val_k = normalize_alias_key(val)
        for mk, mv in val_map.items():
            if normalize_alias_key(str(mv)) == norm_val_k and normalize_loose(str(mk)) in loose_span:
                return True
    # Check negative evidence tokens
    allowed_neg = (
        compiled_parse.allow_negative_values
        if compiled_parse is not None
        else {normalize_alias_key(str(x)) for x in (pcfg.get("allowNegativeValues") or []) if str(x).strip()}
    )
    if normalize_alias_key(val) in allowed_neg:
        if compiled_parse is not None:
            if any(nt in loose_span for nt in compiled_parse.negative_evidence_tokens_loose):
                return True
        else:
            for nt in pcfg.get("negativeEvidenceTokens") or []:
                if normalize_loose(str(nt)) in loose_span:
                    return True
    # Check narrativeTermRules / titleCueRules (allows cleaned canonical atomic terms backed by narrative span)
    if compiled_parse is not None:
        for crules in (compiled_parse.narrative_term_rules, compiled_parse.title_cue_rules):
            if crules:
                extracted_from_span = extract_narrative_terms_from_text(span, crules)
                if any(normalize_alias_key(x) == normalize_alias_key(val) for x in extracted_from_span):
                    return True
    else:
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
            g_looses = compiled.vocab_loose_by_group.get((str(attr["code"]), "", v_ent.group_code))
            if g_looses is not None:
                if any(gl in loose_span for gl in g_looses):
                    return True
            else:
                for norm_a, ent in vocab_bucket.items():
                    if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_span:
                        return True
    # Check coarseCategoryRules mapping (e.g. purity span -> coarse category value, or subtype -> standard class)
    derived = derive_coarse_category(span, pcfg, compiled_parse=compiled_parse)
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
    compiled_parse: CompiledAttrParse | None = None,
) -> str:
    """Restore truncated mid-token segments (and optional space-separated trailing code segments) from `field_text`."""
    if not code_val or not field_text:
        return code_val
    clean_ft = nfkc_clean(field_text)
    out = code_val
    ft_low = clean_ft.lower()
    ft_len = len(clean_ft)
    same_len_ft = len(ft_low) == ft_len

    def _find_token_ci(needle: str) -> tuple[int, int] | None:
        n_low = needle.lower()
        if same_len_ft and len(n_low) == len(needle):
            n_len = len(n_low)
            pos = ft_low.find(n_low)
            while pos >= 0:
                end = pos + n_len
                if _ascii_boundary_ok(clean_ft, pos, end):
                    return pos, end
                pos = ft_low.find(n_low, pos + 1)
            return None
        m = re.search(rf"(?<![A-Za-z0-9]){re.escape(needle)}(?![A-Za-z0-9])", clean_ft, flags=re.IGNORECASE)
        return (m.start(), m.end()) if m else None

    if " " not in out:
        hit_pos = _find_token_ci(out)
        if hit_pos is not None:
            m_ext = _CODE_EXT_CONT_RE.match(clean_ft[hit_pos[1]:])
            if m_ext:
                out = f"{out}{m_ext.group(1)}"

    pcfg = parse_cfg or {}
    if pcfg.get("extendSpaceCodeSegments"):
        req_digit = bool(pcfg.get("spaceSegmentRequireDigit", True))
        req_upper = bool(pcfg.get("spaceSegmentRequireUppercase", False))
        max_extra = int(pcfg.get("spaceSegmentMaxExtra") or 2)
        if compiled_parse is not None:
            seg_re = compiled_parse.space_segment_re or re.compile(r"^[A-Z0-9]{2,6}$")
            reject_res = compiled_parse.space_segment_reject_res
            reject_words: Any = compiled_parse.space_segment_reject_words
            trailing_toks: Any = compiled_parse.strip_trailing_tokens
            rej_lex_keys: frozenset[str] = compiled_parse.space_segment_reject_lex_keys
        else:
            seg_re = re.compile(str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,6}$"))
            reject_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("spaceSegmentRejectPatterns") or []) if str(p).strip())
            reject_words = {str(w).strip().casefold() for w in (pcfg.get("spaceSegmentRejectWords") or []) if str(w).strip()}
            trailing_toks = {str(t).strip().casefold() for t in (pcfg.get("stripTrailingTokens") or []) if str(t).strip()}
            rej_lex_keys = frozenset()
            rej_lex_attrs = pcfg.get("spaceSegmentRejectLexiconAttrs") or []
            if rej_lex_attrs and compiled is not None and compiled.lexicon is not None:
                rej_lex_keys = compiled.lexicon.attr_norm_keys(rej_lex_attrs)

        # Locate `out` in `clean_ft` and inspect immediately following space-separated tokens
        m_pos = _find_token_ci(out)
        if m_pos is not None:
            tail = clean_ft[m_pos[1]:]
            added = 0
            cur_tail = tail
            while added < max_extra:
                m_next = _NEXT_SPACE_TOK_RE.match(cur_tail)
                if not m_next:
                    break
                tok = m_next.group(1)
                after_tok = cur_tail[m_next.end():]
                # Skip if followed immediately by decimal/dimension/unit punctuation or lowercase alpha
                if after_tok and after_tok[0] in ".*×x/":
                    break
                tok_low = tok.casefold()
                if tok_low in trailing_toks or tok_low in reject_words:
                    break
                if req_upper and any(ch.islower() for ch in tok):
                    break
                if not seg_re.fullmatch(tok):
                    break
                if req_digit and not _DIGIT_RE.search(tok):
                    break
                if reject_res and any(rx.search(tok) for rx in reject_res):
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
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> tuple[str, str]:
    """If a text-extracted spec value is immediately followed in `field_text` by a declared attached modifier, include it."""
    if compiled_parse is not None:
        mod_pairs = compiled_parse.extend_attached_modifiers
        stop_follows: Any = compiled_parse.extend_stop_follows
    else:
        mods = sorted([str(m).strip() for m in (parse_cfg.get("extendAttachedModifiers") or []) if str(m).strip()], key=len, reverse=True)
        mod_pairs = tuple((m, m.casefold()) for m in mods)
        stop_follows = [str(sf).strip() for sf in (parse_cfg.get("extendStopFollows") or []) if str(sf).strip()]
    if not mod_pairs or not val_str or not span_str or not field_text:
        return val_str, span_str
    clean_ft = nfkc_clean(field_text)
    clean_ft_low = clean_ft.lower()
    same_len_ft = len(clean_ft_low) == len(clean_ft)
    cur_val = val_str
    cur_span = span_str
    cur_val_low = cur_val.casefold()
    cur_span_low = cur_span.lower()
    if cur_span_low not in clean_ft_low:
        return cur_val, cur_span
    for mod, mod_low in mod_pairs:
        if mod_low in cur_val_low:
            continue
        needle_low = cur_span_low + mod.lower()
        if same_len_ft and len(needle_low) == len(cur_span) + len(mod):
            idx = clean_ft_low.find(needle_low)
            if idx < 0:
                continue
            m_start, m_end = idx, idx + len(needle_low)
        else:
            pat = re.escape(cur_span) + re.escape(mod)
            m = re.search(pat, clean_ft, flags=re.IGNORECASE)
            if not m:
                continue
            m_start, m_end = m.start(), m.end()
        after = clean_ft[m_end:].lstrip()
        if stop_follows and any(after.startswith(sf) for sf in stop_follows):
            continue
        cur_span = clean_ft[m_start:m_end]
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
    model_client: ModelClient | None,
    sem_primary: asyncio.Semaphore | None = None,
    call_tracker: dict[str, int] | None = None,
    skip_llm: bool = False,
    disable_cpu_rules: bool = False,
) -> dict[str, Any]:
    """Run V4 structured direct read + optional single LLM pure-text joint extraction + audit.

    When ``disable_cpu_rules=True``, all pre-extraction structured locking and post-extraction
    CPU heuristic scans/fallbacks/overrides are bypassed so the primary model performs full
    text extraction; legacy structured candidates are still recorded passively in
    ``trace.cpuShadowStructured`` for model-vs-CPU comparison.
    """
    if branch.terminal or not branch.effective_attrs:
        return {
            "attributes": {},
            "oovEvidences": [],
            "calls9bText": 0,
            "textSkipped": True,
            "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "trace": {"terminal": branch.terminal, "structuredLocked": [], "requested9bSlots": []},
        }

    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    visual = None
    if compiled.visual_contract and not disable_cpu_rules:
        contracts = (binding or {}).get("fieldContracts") or {}
        descriptive = set(contracts.get("descriptiveTextFields", ())) | set(contracts.get("labeledTextFields", ()))
        visual = VisualTextEvidence(compiled, branch, field_texts, descriptive, _fold_fn_for(compiled))
        if raw_item is not None:
            raw_item = {k: v for k, v in raw_item.items() if k in field_texts}
    elif compiled.visual_contract and raw_item is not None:
        raw_item = {k: v for k, v in raw_item.items() if k in field_texts}

    cpu_shadow_structured: dict[str, dict[str, Any]] = {}
    if disable_cpu_rules:
        try:
            shadow_cands, _, _ = _extract_structured_candidates(
                compiled, branch, raw_item, field_texts, nested_kv, binding
            )
            cpu_shadow_structured = {
                str(k): {
                    "status": v.get("status"),
                    "value": v.get("value"),
                    "rawValue": v.get("rawValue"),
                    "sourceField": v.get("sourceField"),
                    "locked": bool(v.get("locked")),
                }
                for k, v in shadow_cands.items()
            }
        except Exception:
            cpu_shadow_structured = {}
        candidates, consumed_fields, rejected_struct_fields = {}, set(), set()
    else:
        candidates, consumed_fields, rejected_struct_fields = _extract_structured_candidates(
            compiled, branch, raw_item, field_texts, nested_kv, binding
        )

    locked_codes = [c for c, v in candidates.items() if v.get("locked")]
    pending_attrs = [
        attr for attr in branch.effective_attrs
        if str(attr["code"]) not in set(locked_codes)
    ]

    route_hints = [str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h)]
    unconsumed = (
        False
        if (skip_llm or model_client is None)
        else (
            bool(pending_attrs and field_texts)
            if disable_cpu_rules
            else (
                bool(pending_attrs)
                and _has_unconsumed_text(
                    field_texts, candidates, consumed_fields, rejected_struct_fields, branch, binding, route_hints
                )
            )
        )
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

        def sent(_digest):
            if call_tracker is not None:
                call_tracker["calls9bText"] = int(call_tracker.get("calls9bText", 0)) + 1

        async def _invoke_9b(freq_pen: float | None = None) -> Any:
            return await model_client.chat_completion(
                before_send=sent,
                static_system_prompt=sys_prompt,
                user_content=user_msg,
                tier="default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=2048 if disable_cpu_rules else 1536,
                response_format=schema,
                temperature_override=0.0,
                strict_mode=True,
                required_json_keys=[str(a["code"]) for a in pending_attrs],
                frequency_penalty=freq_pen,
            )

        async def _invoke_9b_with_guard() -> Any:
            try:
                return await _invoke_9b()
            except ModelTruncationError:
                if not disable_cpu_rules:
                    raise
                return await _invoke_9b(freq_pen=0.2)

        if sem_primary is not None:
            async with sem_primary:
                res = await _invoke_9b_with_guard()
        else:
            res = await _invoke_9b_with_guard()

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
    compiled_ap = branch.compiled_attr_parse
    fold_fn = _fold_fn_for(compiled)

    if disable_cpu_rules:
        mf_attrs: dict[str, dict[str, Any]] = {}
        mf_warnings: list[dict[str, Any]] = []
        mf_oovs: list[dict[str, Any]] = []
        mf_oov_seen: set[tuple[str, str, str]] = set()
        lex = compiled.lexicon

        def _is_placeholder_str(v: str) -> bool:
            cl = nfkc_clean(v)
            if not cl:
                return True
            if lex is not None and lex.is_placeholder(cl):
                return True
            return cl.lower() in {"null", "none", "n/a", "na", "unknown", "missing", "-", "--", "无", "未知", "暂无", "其他"}

        # Pass 1: accept model extractions with pure mechanical format parsing & span lookup (no CPU heuristics)
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            cp = compiled_ap.get(code)
            multi = bool(attr.get("multiValue"))
            entry = llm_slots.get(code) if isinstance(llm_slots, dict) else None
            if not isinstance(entry, dict):
                mf_attrs[code] = _make_missing_slot(code, reason="model_missing")
                continue

            src_field = nfkc_clean(entry.get("source_field") or "").strip("[] ")
            span = nfkc_clean(entry.get("span") or "")

            if multi:
                raw_vals = [nfkc_clean(v) for v in (entry.get("values") or []) if isinstance(v, (str, int, float)) and not _is_placeholder_str(str(v))]
                if not raw_vals:
                    mf_attrs[code] = _make_missing_slot(code, reason="model_empty")
                    continue
                parsed_multi = _parse_slot_value(
                    attr, raw_vals, compiled, branch_cat=branch_cat, brand_cid=None, span=span, source_field=src_field, compiled_parse=cp
                )
                eff_vals = parsed_multi["values"] if (parsed_multi["status"] == "ok" and parsed_multi["values"]) else raw_vals
                grounded, matched_field, fb_used, _ = verify_span_in_fields(
                    span or eff_vals[0], src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                )
                _bump_span(code, ("fallbackHit" if fb_used else "directHit") if grounded else "rejected")
                mf_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": raw_vals,
                    "value": eff_vals,
                    "values": eff_vals,
                    "parsedValue": eff_vals,
                    "source": "text",
                    "sourceField": matched_field or src_field,
                    "span": span or "、".join(raw_vals),
                    "spanFallbackField": bool(fb_used),
                    **({"spanSoftMatch": True} if not grounded else {}),
                }
            else:
                raw_val = entry.get("value")
                raw_str = nfkc_clean(raw_val) if raw_val is not None else ""
                if _is_placeholder_str(raw_str):
                    mf_attrs[code] = _make_missing_slot(code, reason="model_empty")
                    continue
                parsed_single = _parse_slot_value(
                    attr, raw_str, compiled, branch_cat=branch_cat, brand_cid=None, span=span, source_field=src_field, compiled_parse=cp
                )
                if (
                    parsed_single["status"] != "ok"
                    and parsed_single.get("warning") == "missing_explicit_unit"
                    and span
                    and span != raw_str
                ):
                    raw_nums = [n.rstrip("0").rstrip(".") if "." in n else n for n in _SPAN_DIGITS_RE.findall(raw_str)]
                    parsed_from_span = _parse_slot_value(
                        attr, span, compiled, branch_cat=branch_cat, brand_cid=None, span=span, source_field=src_field, compiled_parse=cp
                    )
                    if parsed_from_span["status"] == "ok":
                        pv = parsed_from_span.get("parsedValue")
                        src_axes = (pv.get("sourceAxes") or pv.get("axes") or []) if isinstance(pv, dict) else []
                        span_nums = [str(x).rstrip("0").rstrip(".") if "." in str(x) else str(x) for x in src_axes]
                        if raw_nums and span_nums and raw_nums == span_nums:
                            parsed_single = parsed_from_span
                if parsed_single["status"] == "unverifiable":
                    mf_attrs[code] = _make_unverifiable_slot(
                        code,
                        label=str(parsed_single.get("unverifiableLabel") or "无法判定"),
                        reason=str(parsed_single.get("warning") or "model_unverifiable"),
                        source_field=src_field,
                        span=span or raw_str,
                    )
                    continue
                eff_val = parsed_single["value"] if (parsed_single["status"] == "ok" and parsed_single["value"] is not None) else raw_str
                eff_vals = parsed_single["values"] if (parsed_single["status"] == "ok" and parsed_single["values"]) else [str(eff_val)]
                eff_parsed = parsed_single.get("parsedValue") if parsed_single["status"] == "ok" else raw_str

                grounded, matched_field, fb_used, _ = verify_span_in_fields(
                    span or raw_str, src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                )
                if not grounded and span and raw_str != span:
                    grounded, matched_field, fb_used, _ = verify_span_in_fields(
                        raw_str, src_field, field_texts, allow_fallback=True, fold_fn=fold_fn
                    )
                _bump_span(code, ("fallbackHit" if fb_used else "directHit") if grounded else "rejected")
                if not grounded:
                    mf_warnings.append({"attr": code, "reason": "span_soft_match", "span": span, "sourceField": src_field, "value": raw_str})
                mf_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": raw_str,
                    "value": eff_val,
                    "values": eff_vals,
                    "parsedValue": eff_parsed,
                    "source": "text",
                    "sourceField": matched_field or src_field,
                    "span": span or raw_str,
                    "spanFallbackField": bool(fb_used),
                    **({"spanSoftMatch": True} if not grounded else {}),
                }

        # Pass 2: normalize brand first so brand-scoped slots (e.g. series) resolve under canonical brand
        mf_brand_cid: str | None = None
        mf_brand_val: str | None = None
        brand_attr = next((a for a in branch.effective_attrs if str(a["code"]) == "brand"), None)
        if brand_attr is not None and mf_attrs.get("brand", {}).get("status") == "ok":
            b_oovs: list[dict[str, Any]] = []
            b_orig = dict(mf_attrs["brand"])
            b_norm = _normalize_slot_with_lexicon(
                compiled, branch_cat, brand_attr, b_orig, brand_cid=None, compiled_parse=compiled_ap.get("brand"), oov_out=b_oovs
            )
            mf_attrs["brand"] = b_norm
            if b_norm.get("status") == "ok":
                mf_brand_cid = str(b_norm.get("conceptId") or "").strip() or None
                mf_brand_val = str(b_norm.get("value") or "").strip() or None
            if b_oovs:
                for ev in b_oovs:
                    rv = str(ev.get("rawValue") or b_orig.get("rawValue") or "").strip()
                    ns = lex.normalize(rv, attr_code="brand") if lex is not None else rv.lower()
                    dk = ("brand", str(b_orig.get("sourceField") or ""), ns)
                    if rv and dk not in mf_oov_seen:
                        mf_oov_seen.add(dk)
                        mf_oovs.append({
                            "attrCode": "brand",
                            "rawValue": rv,
                            "normalizedSurface": ns,
                            "span": str(b_orig.get("span") or rv),
                            "source": "text",
                            "sourceField": str(b_orig.get("sourceField") or ""),
                            "spanCodepoints": None,
                            "part": "primary",
                            "brandConceptId": None,
                            "brandValue": None,
                            "missReason": str(ev.get("missReason") or "lexicon_oov"),
                            "revertedToStructured": False,
                            "isMultiAtom": False,
                        })

        for attr in branch.effective_attrs:
            code = str(attr["code"])
            if code == "brand":
                continue
            slot = mf_attrs.get(code)
            if not slot or slot.get("status") != "ok":
                continue
            cp = compiled_ap.get(code)
            slot_oovs: list[dict[str, Any]] = []
            orig_slot = dict(slot)
            norm_slot = _normalize_slot_with_lexicon(
                compiled, branch_cat, attr, orig_slot, brand_cid=mf_brand_cid, compiled_parse=cp, oov_out=slot_oovs
            )
            mf_attrs[code] = norm_slot
            if slot_oovs:
                src_fk = str(orig_slot.get("sourceField") or "")
                part_o = str((attr.get("parseConfig") or {}).get("part") or "primary").strip() or "primary"
                for ev in slot_oovs:
                    rv = str(ev.get("rawValue") or "").strip()
                    if not rv:
                        continue
                    ns = lex.normalize(rv, attr_code=code) if lex is not None else rv.lower()
                    dk = (code, src_fk, ns)
                    if dk in mf_oov_seen:
                        continue
                    mf_oov_seen.add(dk)
                    mf_oovs.append({
                        "attrCode": code,
                        "rawValue": rv,
                        "normalizedSurface": ns,
                        "span": str(ev.get("spanHint") or orig_slot.get("span") or rv),
                        "source": "text",
                        "sourceField": src_fk,
                        "spanCodepoints": None,
                        "part": part_o,
                        "brandConceptId": mf_brand_cid,
                        "brandValue": mf_brand_val,
                        "missReason": str(ev.get("missReason") or "lexicon_oov"),
                        "revertedToStructured": False,
                        "isMultiAtom": bool(ev.get("isMultiAtom", False)),
                    })

        # Pass 3: clean visual evidence states without CPU text-regex gating
        mf_visual_states: dict[str, dict[str, Any]] = {}
        if compiled.visual_contract:
            oov_attr_codes = {str(ev.get("attrCode") or "") for ev in mf_oovs}
            for vslot in compiled.visual_contract.branches.get(branch_cat, ()):
                vc = vslot.code
                sl = mf_attrs.get(vc) or {}
                if sl.get("status") == "ok":
                    mf_visual_states[vc] = {"state": "present", "reason": "model_text", "sourceField": sl.get("sourceField", "")}
                elif vc in oov_attr_codes:
                    mf_visual_states[vc] = {"state": "oov", "reason": "lexicon_oov", "sourceField": sl.get("sourceField", "")}
                elif sl.get("status") == "unverifiable":
                    mf_visual_states[vc] = {"state": "unverifiable", "reason": "model_unverifiable", "sourceField": sl.get("sourceField", "")}
                else:
                    mf_visual_states[vc] = {"state": "absent", "reason": "model_text_missing"}

        return {
            "attributes": mf_attrs,
            "oovEvidences": mf_oovs,
            "calls9bText": calls_9b_text,
            "textSkipped": calls_9b_text == 0,
            "spanStats": span_stats,
            "trace": {
                "terminal": False,
                "disableCpuRules": True,
                "structuredLocked": [],
                "structuredCandidates": [],
                "cpuShadowStructured": cpu_shadow_structured,
                "unconsumedText": unconsumed,
                "llm9b": llm_trace,
                "auditWarnings": mf_warnings,
                **({"visualEvidence": mf_visual_states} if compiled.visual_contract else {}),
            },
        }
    cr = compiled.compiled_route
    b_ds = str((binding or {}).get("datasetName") or "")
    bmeta = cr.bindings_meta.get(b_ds) if (cr is not None and b_ds) else None
    contracts = (binding or {}).get("fieldContracts") or {}
    if bmeta is not None:
        desc_fields_ordered = list(bmeta.desc_fields)
        desc_fields: Any = bmeta.desc_fields_set
        labeled_fields: Any = bmeta.labeled_text_fields
        text_ctx_fields: Any = bmeta.text_ctx_fields
    else:
        desc_fields_ordered = list(
            dict.fromkeys(str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f))
        )
        desc_fields = set(desc_fields_ordered)
        labeled_fields = {str(f) for f in (contracts.get("labeledTextFields") or []) if str(f)}
        text_ctx_fields = desc_fields | labeled_fields
    all_listing_text = " ".join(field_texts.values())
    folded_all_listing = fold_fn(all_listing_text) if fold_fn is not None else all_listing_text
    brand_cid_prelim = _resolve_brand_concept_id(compiled, branch_cat, candidates)

    final_attrs: dict[str, dict[str, Any]] = {}
    audit_warnings: list[dict[str, Any]] = []
    oov_evidences: list[dict[str, Any]] = []
    oov_seen_keys: set[tuple[str, str, str]] = set()
    staged_early_oovs: list[tuple[str, dict[str, Any], dict[str, Any], list[dict[str, Any]]]] = []
    r65_alt_series_candidates: dict[str, dict[str, Any]] = {}
    lex_has_r65 = bool(compiled.lexicon is not None and compiled.lexicon.has_r65)

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cp = compiled_ap.get(code)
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
            locked_slot = {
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
            final_attrs[code] = locked_slot
            if lex_has_r65 and code == "series":
                r65_alt_series_candidates["structured"] = dict(locked_slot)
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
                    compiled_parse=cp,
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
                                item_v, span, attr, compiled, branch_cat=branch_cat, brand_cid=brand_cid_prelim, compiled_parse=cp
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
                    compiled_parse=cp,
                )
                if visual and code in visual.rules and raw_val is not None and parsed_single["status"] != "ok":
                    visual.model_candidate(code, src_field, span, parsed_single.get("warning"))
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
                        if visual:
                            visual.note(code, "ungrounded", g_reason, src_field)
                        audit_warnings.append({"attr": code, "reason": g_reason, "span": span, "sourceField": src_field, "value": raw_val})
                    elif not _value_consistent_with_span(
                        str(parsed_single["value"]),
                        span,
                        attr,
                        compiled,
                        is_numeric_or_pattern=is_num_or_pat,
                        branch_cat=branch_cat,
                        brand_cid=brand_cid_prelim,
                        compiled_parse=cp,
                    ):
                        _bump_span(code, "rejected")
                        if visual:
                            visual.rejected(code, matched_field or src_field, span, "value_inconsistent_with_span")
                        audit_warnings.append({"attr": code, "reason": "value_inconsistent_with_span", "span": span, "value": parsed_single["value"]})
                    else:
                        # If span itself contains an unverifiable slash range/pattern, mark unverifiable instead of truncating!
                        if is_num_or_pat and span:
                            span_chk = _parse_slot_value(
                                attr, span, compiled, branch_cat=branch_cat, span=span, source_field=matched_field or src_field, compiled_parse=cp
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
                                    compiled_parse=cp,
                                )
                                if extended != final_single_val:
                                    re_ext = parse_identifier_value(extended, pcfg, from_structured=False, compiled_parse=cp)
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
                                    compiled_parse=cp,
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
                                attr, span, compiled, branch_cat=branch_cat, span=span, source_field=matched_field or src_field, compiled_parse=cp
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

        # Preserve structured & text series candidates for post-brand R6.5 fallback when R6.5 is active
        if lex_has_r65 and code == "series":
            if cand is not None and cand.get("status") == "ok":
                r65_alt_series_candidates["structured"] = {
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
            if text_accepted is not None and text_accepted.get("status") == "ok":
                r65_alt_series_candidates["text"] = dict(text_accepted)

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
                sec_struct_set: Any = (
                    cp.secondary_structured_values
                    if cp is not None
                    else {
                        normalize_alias_key(str(x))
                        for x in (pcfg.get("secondaryStructuredValues") or [])
                        if str(x).strip()
                    }
                )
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
                            compiled, branch_cat, code, s_val, t_val, pcfg, brand_cid=brand_cid_prelim, compiled_parse=cp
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
                cue_rules_eff: Any = cp.title_cue_rules if cp is not None else pcfg["titleCueRules"]
                for cf in pcfg.get("cueExtractFromFields") or []:
                    ftxt = field_texts.get(str(cf), "")
                    if not ftxt:
                        continue
                    folded_ft = fold_fn(ftxt) if fold_fn is not None else ftxt
                    found_cues = extract_narrative_terms_from_text(folded_ft, cue_rules_eff)
                    if found_cues:
                        if not extra_field:
                            extra_field = str(cf)
                            extra_span = ftxt
                        for fc in found_cues:
                            if fc not in extra_hits:
                                extra_hits.append(fc)

            # Full-field public lexicon scan (supports wildcard field prefixes like "raw_specs.*")
            if compiled.lexicon is not None and pcfg.get("lexiconScanFields"):
                lex_pol: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
                excl_key_res = (
                    cp.lexicon_scan_exclude_key_res
                    if cp is not None
                    else tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("lexiconScanExcludeKeyPatterns") or []) if str(p).strip())
                )
                scan_mask_res = (
                    cp.lexicon_scan_mask_res
                    if cp is not None
                    else tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("lexiconScanMaskRegexes") or []) if str(p).strip())
                )
                labeled_set = labeled_fields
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
            if (cp is not None and cp.field_kv_trigger_rules) or (cp is None and pcfg.get("fieldKvTriggerRules")):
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
                    if cp is not None:
                        for kv_rule in cp.field_kv_trigger_rules:
                            if kv_rule.key_re is not None and not kv_rule.key_re.search(folded_k):
                                continue
                            if kv_rule.value_re.search(folded_v):
                                if kv_rule.exclude_value_re is not None and kv_rule.exclude_value_re.search(folded_v):
                                    continue
                                if kv_rule.canonical not in extra_hits:
                                    if not extra_field:
                                        extra_field = fk
                                        extra_span = fv
                                    extra_hits.append(kv_rule.canonical)
                    else:
                        for rule in pcfg.get("fieldKvTriggerRules") or []:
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
            compiled,
            branch_cat,
            branch.effective_attrs_by_code["brand"],
            final_attrs["brand"],
            compiled_parse=compiled_ap.get("brand"),
        )
    brand_cid = _resolve_brand_concept_id(compiled, branch_cat, final_attrs)

    # Post-pass 1: strip parent attribute prefix (R6.3 CJK + Latin via public lexicon brand aliases)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if not pcfg.get("stripParentAttrPrefix"):
            continue
        cp = compiled_ap.get(code)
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
                    g_aliases = compiled.vocab_aliases_by_group.get((sc_code, "", p_ent.group_code))
                    if g_aliases is not None:
                        parent_vals.extend(g_aliases)
                    else:
                        for ent in p_vocab.values():
                            if ent.group_code == p_ent.group_code and ent.raw_alias:
                                parent_vals.append(ent.raw_alias)
            if sc_code == "brand" and brand_cid and compiled.lexicon is not None:
                parent_vals.extend(compiled.lexicon.brand_surfaces_for(brand_cid))
        if parent_vals:
            protected_norms: frozenset[str] = frozenset()
            extra_suffixes: tuple[str, ...] | None = None
            use_lex_sfxs = False
            if compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code):
                cur_val = slot["value"]
                folded_v = fold_fn(cur_val) if fold_fn is not None else cur_val
                if compiled.lexicon.lookup(code, folded_v, category=branch_cat, brand_concept_id=brand_cid).matched:
                    protected_norms = frozenset({normalize_alias_key(folded_v), normalize_alias_key(cur_val)})
                if cp is not None:
                    use_lex_sfxs = True
                else:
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
                compiled_parse=cp,
                use_lexicon_suffixes=use_lex_sfxs,
            )
            if re_clean["status"] == "ok" and re_clean.get("value") and not is_unknown_value(
                re_clean["value"],
                unknown_sentinels=compiled.unknown_sentinels,
                default_negative_sentinels=compiled.default_negative_sentinels,
                attr_parse_cfg=pcfg,
                compiled_parse=cp,
            ):
                slot["value"] = re_clean["value"]
                slot["values"] = [re_clean["value"]]
                if isinstance(slot.get("parsedValue"), str):
                    slot["parsedValue"] = re_clean.get("parsedValue", re_clean["value"])
            else:
                audit_warnings.append({"attr": code, "reason": "invalid_after_parent_prefix_strip", "value": slot["value"]})
                final_attrs[code] = _make_missing_slot(code, reason="invalid_after_parent_prefix_strip")

    # Post-pass 1.2 (R6.5): Filter logo marks / pattern words on `series` AFTER brand_cid is finalized
    # and fall back to another valid series candidate (or leave missing for Phase B1 title scan).
    if lex_has_r65 and compiled.lexicon is not None and "series" in branch.effective_attrs_by_code:
        s_attr_r65 = branch.effective_attrs_by_code["series"]
        s_pcfg_r65 = s_attr_r65.get("parseConfig") or {}
        s_cp_r65 = compiled_ap.get("series")

        def _series_slot_r65_reason(sl: dict[str, Any] | None) -> str:
            if not isinstance(sl, dict) or sl.get("status") != "ok":
                return ""
            for cand_txt in (sl.get("value"), sl.get("rawValue"), sl.get("span")):
                if isinstance(cand_txt, str) and cand_txt.strip():
                    hit_r65, r65_r = compiled.lexicon.is_r65_non_series(
                        cand_txt,
                        brand_concept_id=brand_cid,
                        parse_cfg=s_pcfg_r65,
                        compiled_parse=s_cp_r65,
                        unknown_sentinels=compiled.unknown_sentinels,
                        fold_fn=fold_fn,
                    )
                    if hit_r65:
                        return r65_r
            return ""

        cur_ser_r65 = final_attrs.get("series")
        if cur_ser_r65 and cur_ser_r65.get("status") == "ok":
            r65_hit_reason = _series_slot_r65_reason(cur_ser_r65)
            if r65_hit_reason:
                audit_warnings.append(
                    {"attr": "series", "reason": r65_hit_reason, "value": cur_ser_r65.get("value")}
                )
                alt_order = ("text", "structured") if cur_ser_r65.get("source") == "structured" else ("structured", "text")
                replacement_slot: dict[str, Any] | None = None
                for alt_k in alt_order:
                    alt_c = r65_alt_series_candidates.get(alt_k)
                    if alt_c is not None and not _series_slot_r65_reason(alt_c):
                        replacement_slot = dict(alt_c)
                        break
                if replacement_slot is not None:
                    final_attrs["series"] = replacement_slot
                else:
                    final_attrs["series"] = _make_missing_slot("series", reason=r65_hit_reason)
        elif cur_ser_r65 and cur_ser_r65.get("status") == "unverifiable":
            surviving_cands: list[dict[str, Any]] = []
            dropped_any = False
            for alt_k in ("structured", "text"):
                alt_c = r65_alt_series_candidates.get(alt_k)
                if alt_c is None:
                    continue
                if _series_slot_r65_reason(alt_c):
                    dropped_any = True
                else:
                    surviving_cands.append(dict(alt_c))
            if dropped_any:
                if len(surviving_cands) == 1:
                    final_attrs["series"] = surviving_cands[0]
                elif len(surviving_cands) == 0:
                    final_attrs["series"] = _make_missing_slot("series", reason="r65_conflict_dropped")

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
                if len(on) >= 2 and _matches_prefix_or_suffix_short_num(val_norm, on):
                    dropped = True
                    break
        if dropped:
            audit_warnings.append({"attr": code, "reason": "cross_attr_collision_rejected", "value": slot["value"]})
            final_attrs[code] = _make_missing_slot(code, reason="cross_attr_collision_rejected")

    # Pre-pass 1.9: enforce part/local-context and cross-attribute span guards BEFORE derivation & fallback scans
    # so rejected text slots never pollute derived slots and allow fallback scans to recover valid evidence.
    def _reject_slot(code, slot, reason):
        if visual:
            visual.rejected(code, slot.get("sourceField", ""), slot.get("span", ""), reason)
        return _make_missing_slot(code, reason=reason)

    def _visual_exception(code, slot):
        if visual and code in visual.rules and slot.get("source") in ("structured", "text"):
            return visual.exception(code, slot.get("sourceField", ""), slot.get("span") or slot.get("rawValue"))
        return None

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        cp = compiled_ap.get(code)
        ok_ctx, ctx_reason = _check_part_and_local_context(
            code,
            slot,
            attr,
            field_texts,
            all_listing_text,
            text_ctx_fields,
            fold_fn=fold_fn,
            compiled_parse=cp,
            folded_all_listing=folded_all_listing,
        )
        if ok_ctx and (exception := _visual_exception(code, slot)):
            ok_ctx, ctx_reason = False, exception
        if not ok_ctx:
            audit_warnings.append({"attr": code, "reason": ctx_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, ctx_reason)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        cp = compiled_ap.get(code)
        ok_xspan, xspan_reason = _check_cross_attr_span_exclusion(
            slot, attr, final_attrs, field_texts, fold_fn=fold_fn, compiled_parse=cp
        )
        if not ok_xspan:
            audit_warnings.append({"attr": code, "reason": xspan_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, xspan_reason)
            continue
        ok_scope, scope_reason = _check_scope_attr_span_guard(
            code, slot, attr, compiled, branch, field_texts, final_attrs, binding, brand_cid, fold_fn=fold_fn
        )
        if not ok_scope:
            audit_warnings.append({"attr": code, "reason": scope_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, scope_reason)

    def _run_derivations_and_coarse_canon() -> None:
        folded_all_txt = folded_all_listing
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            pcfg = attr.get("parseConfig") or {}
            cp = compiled_ap.get(code)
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
                    derived_cat = derive_coarse_category(src_slot["value"], pcfg, compiled_parse=cp)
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
                    if cp is not None:
                        blocked = any(rx.search(folded_all_txt) for rx in cp.derive_if_missing_block_patterns)
                        derived_fb = (
                            derive_coarse_category(src_slot["value"], {}, compiled_rules=cp.derive_if_missing_rules)
                            if not blocked
                            else None
                        )
                    else:
                        block_pats = pcfg.get("deriveIfMissingBlockPatterns") or []
                        blocked = any(re.search(str(bp), folded_all_txt, flags=re.IGNORECASE) for bp in block_pats if bp)
                        if not blocked:
                            d_rules = pcfg.get("deriveIfMissingRules") or []
                            derived_fb = derive_coarse_category(src_slot["value"], {"coarseCategoryRules": d_rules})
                        else:
                            derived_fb = None
                    if not blocked and derived_fb:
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
                        lex_pol: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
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
                                if cp is not None:
                                    for crule in cp.coarse_category_rules:
                                        if crule.category == val_canon:
                                            if any(rx.search(span_str) for rx in crule.patterns):
                                                span_supports_val = True
                                                break
                                else:
                                    for rule in coarse_rules:
                                        if str(rule.get("category") or "").strip() == val_canon:
                                            if any(re.search(str(pat), span_str, flags=re.IGNORECASE) for pat in (rule.get("patterns") or []) if pat):
                                                span_supports_val = True
                                                break
                                if not span_supports_val and v_ent is not None:
                                    loose_sp = normalize_loose(span_str)
                                    g_looses = compiled.vocab_loose_by_group.get((code, "", v_ent.group_code))
                                    if g_looses is not None:
                                        if any(gl in loose_sp for gl in g_looses):
                                            span_supports_val = True
                                    else:
                                        for ent in vocab_bucket.values():
                                            if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_sp:
                                                span_supports_val = True
                                                break
                            if span_supports_val and val_canon:
                                mapped_cat = val_canon
                            elif coarse_rules:
                                mapped_cat = derive_coarse_category(span_str, pcfg, compiled_parse=cp)
                    if mapped_cat is None and val_canon is not None:
                        mapped_cat = val_canon
                if mapped_cat is None and coarse_rules:
                    mapped_cat = derive_coarse_category(cur_slot["value"], pcfg, compiled_parse=cp)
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

    def _mask_text_for_scan(
        txt: str,
        fb_cfg: dict[str, Any],
        *,
        compiled_mask: CompiledMaskConfig | None = None,
    ) -> str:
        masked = fold_fn(nfkc_clean(txt)) if fold_fn is not None else nfkc_clean(txt)
        if compiled_mask is not None:
            for rx in compiled_mask.mask_regexes:
                masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
            for rx in compiled_mask.mask_terms_res:
                masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
            mask_attrs: Any = compiled_mask.mask_extracted_attrs
        else:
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
                is_aw = bool(tok.isascii() and tok.replace(" ", "").isalnum())
                masked = _mask_literal_ci(masked, tok, ascii_word=is_aw)
        if compiled_mask is not None:
            for mrule in compiled_mask.mask_attr_spans_when:
                mslot = final_attrs.get(mrule.attr)
                if not mslot or mslot.get("status") != "ok":
                    continue
                if mrule.only_when_non_derived and mslot.get("source") == "derived":
                    continue
                sp_raw = str(mslot.get("span") or "").strip()
                if len(sp_raw) < 2:
                    continue
                sp_f = fold_fn(nfkc_clean(sp_raw)) if fold_fn is not None else nfkc_clean(sp_raw)
                if mrule.excl_span_res and any(rx.search(sp_f) for rx in mrule.excl_span_res):
                    continue
                pat_ok = bool(mrule.req_span_res and any(rx.search(sp_f) for rx in mrule.req_span_res))
                cid_ok = bool(mrule.req_cids and str(mslot.get("conceptId") or "") in mrule.req_cids)
                val_ok = bool(mrule.req_vals and str(mslot.get("value") or "") in mrule.req_vals)
                if pat_ok or cid_ok or val_ok or (not mrule.req_span_res and not mrule.req_cids and not mrule.req_vals):
                    masked = _mask_literal_ci(masked, sp_f, skip_pre_res=mrule.skip_pre_res)
        else:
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
                    skip_pre_res_fb = tuple(re.compile(str(p), re.IGNORECASE) for p in (mrule.get("skipPrecededByPatterns") or []) if str(p).strip())
                    masked = _mask_literal_ci(masked, sp_f, skip_pre_res=skip_pre_res_fb)
        return masked

    def _find_delimited_list_first(
        attr: dict[str, Any],
        dl_cfg: dict[str, Any],
        *,
        compiled_parse: CompiledAttrParse | None = None,
    ) -> tuple[str, str, str, str] | None:
        """Scan configured text fields for an explicit delimiter-separated concept list and return its first item."""
        if compiled.lexicon is None:
            return None
        code = str(attr["code"])
        cdl: CompiledDelimitedListConfig | None = compiled_parse.delimited_list_override if compiled_parse is not None else None
        if cdl is not None:
            dl_fields: Any = cdl.fields
            min_valid = cdl.min_valid
            dl_pol: Any = cdl.dl_policy
            sec_item_attrs: Any = cdl.secondary_item_attrs
            allow_sec_phrase = cdl.allow_sec_phrase
            sec_phrase_pol: Any = cdl.sec_phrase_policy
            run_re = cdl.run_re
            split_re = cdl.split_re
            dl_mask = cdl.mask_cfg
        else:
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
            dl_mask = None

        for fk in dl_fields:
            ftxt = field_texts.get(fk, "")
            if not ftxt:
                continue
            masked = _mask_text_for_scan(ftxt, dl_cfg, compiled_mask=dl_mask)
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
                        code,
                        probe,
                        attr,
                        field_texts,
                        all_listing_text,
                        text_ctx_fields,
                        fold_fn=fold_fn,
                        compiled_parse=compiled_parse,
                        folded_all_listing=folded_all_listing,
                    )
                    if ok_ctx:
                        return (chosen_hit.canonical_label, chosen_hit.concept_id, chosen_span, fk)
        return None

    def _run_fallback_scan_for_attr(
        attr: dict[str, Any],
        fb_cfg: dict[str, Any],
        *,
        exclude_secondary_set: set[str] | frozenset[str] | None = None,
        compiled_parse: CompiledAttrParse | None = None,
        compiled_fb: CompiledFallbackScan | None = None,
    ) -> tuple[str, str, str] | None:
        cp = compiled_parse if compiled_parse is not None else compiled_ap.get(str(attr["code"]))
        cfb = compiled_fb if compiled_fb is not None else (cp.fallback_scan if cp is not None else None)
        if cfb is not None and cfb.passes:
            for pass_cfb in cfb.passes:
                res_p = _run_fallback_scan_for_attr(
                    attr,
                    dict(pass_cfb.raw),
                    exclude_secondary_set=exclude_secondary_set,
                    compiled_parse=cp,
                    compiled_fb=pass_cfb,
                )
                if res_p is not None:
                    return res_p
            return None
        if cfb is None and isinstance(fb_cfg.get("passes"), list) and fb_cfg["passes"]:
            base_cfg = {k: v for k, v in fb_cfg.items() if k != "passes"}
            for pass_cfg in fb_cfg["passes"]:
                if not isinstance(pass_cfg, dict):
                    continue
                merged_pass = {**base_cfg, **pass_cfg}
                res_p = _run_fallback_scan_for_attr(attr, merged_pass, exclude_secondary_set=exclude_secondary_set, compiled_parse=cp)
                if res_p is not None:
                    return res_p
            return None

        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if cfb is not None:
            fb_fields: Any = cfb.fields
            fb_mode = cfb.mode
            fb_exclude_res = cfb.exclude_res
            fb_req_match_res = cfb.require_match_res
            fb_mask = cfb.mask_cfg
        else:
            fb_fields = [str(f) for f in (fb_cfg.get("fields") or []) if str(f)]
            fb_mode = str(fb_cfg.get("mode") or "coarse_rules").strip().lower()
            fb_exclude_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (fb_cfg.get("excludePatterns") or []) if str(p).strip())
            fb_req_match_res = tuple(re.compile(str(p), re.IGNORECASE) for p in (fb_cfg.get("requireMatchPatterns") or []) if str(p).strip())
            fb_mask = None
        found_fb: tuple[str, str, str] | None = None

        for fk in fb_fields:
            ftxt = field_texts.get(fk, "")
            if not ftxt:
                continue
            masked = _mask_text_for_scan(ftxt, fb_cfg, compiled_mask=fb_mask)
            if fb_mode == "coarse_rules":
                if cp is not None:
                    for crule in cp.coarse_category_rules:
                        for prx in crule.patterns_longest_first:
                            m = prx.search(masked)
                            if not m:
                                continue
                            sp = m.group(0).strip()
                            if not sp:
                                continue
                            if fb_exclude_res and any(rx.search(sp) for rx in fb_exclude_res):
                                continue
                            chk = _parse_slot_value(attr, crule.category, compiled, branch_cat=branch_cat, span=sp, source_field=fk, compiled_parse=cp)
                            if chk["status"] == "ok" and chk.get("value"):
                                probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": str(chk["value"])}
                                ok_ctx, _ = _check_part_and_local_context(
                                    code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                                )
                                if ok_ctx:
                                    found_fb = (str(chk["value"]), sp, fk)
                                    break
                        if found_fb:
                            break
                else:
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
                            if fb_exclude_res and any(rx.search(sp) for rx in fb_exclude_res):
                                continue
                            chk = _parse_slot_value(attr, cat, compiled, branch_cat=branch_cat, span=sp, source_field=fk, compiled_parse=cp)
                            if chk["status"] == "ok" and chk.get("value"):
                                probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": str(chk["value"])}
                                ok_ctx, _ = _check_part_and_local_context(
                                    code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                                )
                                if ok_ctx:
                                    found_fb = (str(chk["value"]), sp, fk)
                                    break
                        if found_fb:
                            break
            elif fb_mode == "terms":
                if cfb is not None:
                    terms_iter = cfb.terms_compiled
                else:
                    terms_raw = sorted([str(t).strip() for t in (fb_cfg.get("terms") or []) if str(t).strip()], key=len, reverse=True)
                    term_map = fb_cfg.get("termMap") or {}
                    terms_iter = tuple(
                        (
                            t,
                            re.compile(re.escape(fold_fn(t) if fold_fn is not None else t), re.IGNORECASE),
                            str(term_map[t]) if t in term_map and term_map[t] else None,
                        )
                        for t in terms_raw
                    )
                for _term, t_rx, mapped_val in terms_iter:
                    m = t_rx.search(masked)
                    if not m:
                        continue
                    sp = m.group(0).strip()
                    ctx_start = max(0, m.start() - 3)
                    ctx_end = min(len(masked), m.end() + 2)
                    local_ctx = masked[ctx_start:ctx_end]
                    if fb_exclude_res and any(rx.search(local_ctx) for rx in fb_exclude_res):
                        continue
                    target_val = mapped_val or sp
                    chk = _parse_slot_value(attr, target_val, compiled, branch_cat=branch_cat, span=sp, source_field=fk, compiled_parse=cp)
                    if chk["status"] == "ok" and chk.get("value"):
                        final_v = str(chk["value"])
                        if pcfg.get("canonicalizeToCoarse"):
                            v_ent = (compiled.vocab_by_attr_scope.get((code, "")) or {}).get(normalize_alias_key(final_v))
                            if v_ent is not None:
                                final_v = v_ent.canonical_name
                            else:
                                dc = derive_coarse_category(final_v, pcfg, compiled_parse=cp)
                                if dc:
                                    final_v = dc
                        probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": final_v}
                        ok_ctx, _ = _check_part_and_local_context(
                            code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                        )
                        if ok_ctx:
                            lex_pol_t: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
                            pref_enc_t = cp.lexicon_policy.prefer_longer_enclosing_surface if cp is not None else bool(lex_pol_t.get("preferLongerEnclosingSurface"))
                            if compiled.lexicon is not None and pref_enc_t:
                                enc_t = compiled.lexicon.find_longer_enclosing_surface(
                                    code, masked, sp, category=branch_cat, policy=lex_pol_t
                                )
                                if enc_t is not None:
                                    _ecid, elabel, everb, _esurf = enc_t
                                    probe_et = {"status": "ok", "source": "text", "sourceField": fk, "span": everb, "value": elabel}
                                    ok_et, _ = _check_part_and_local_context(
                                        code, probe_et, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                                    )
                                    if ok_et:
                                        final_v, sp = elabel, everb
                            found_fb = (final_v, sp, fk)
                            break
            elif fb_mode == "lexicon_scan" and compiled.lexicon is not None:
                if cfb is not None and cfb.lex_policy is not None:
                    lex_pol_fb: Any = cfb.lex_policy
                    priority_cids: Any = cfb.priority_cids
                    pre_masked = apply_pre_normalize_patterns(masked, None, compiled_pairs=cfb.lex_policy.pre_normalize_patterns)
                    multi_target = cfb.lex_policy.multi_distinct_target_concept_id
                    split_re_gap = cfb.multi_gap_re
                    allow_adj = cfb.lex_policy.detect_concatenated_multi_distinct and cfb.allow_adjacent_concat_multi
                    allow_standalone = cfb.allow_standalone_token_scan
                    excl_toks: Any = cfb.exclude_standalone_tokens
                    tok_pol: Any = cfb.tok_policy
                else:
                    lex_pol_fb = dict(pcfg.get("lexiconResolvePolicy") or {})
                    lex_pol_fb.setdefault("minScanSurfaceLen", int(fb_cfg.get("minScanSurfaceLen") or 2))
                    if fb_cfg.get("negativePrefixPatterns"):
                        lex_pol_fb["negativePrefixPatterns"] = list(
                            dict.fromkeys([*(lex_pol_fb.get("negativePrefixPatterns") or ()), *fb_cfg["negativePrefixPatterns"]])
                        )
                    if fb_cfg.get("negativeSuffixPatterns"):
                        lex_pol_fb["negativeSuffixPatterns"] = list(
                            dict.fromkeys([*(lex_pol_fb.get("negativeSuffixPatterns") or ()), *fb_cfg["negativeSuffixPatterns"]])
                        )
                    if fb_cfg.get("rejectConceptIds"):
                        lex_pol_fb["rejectConceptIds"] = sorted(set(lex_pol_fb.get("rejectConceptIds") or ()) | set(fb_cfg["rejectConceptIds"]))
                    if fb_cfg.get("rejectAncestorConceptIds"):
                        lex_pol_fb["rejectAncestorConceptIds"] = sorted(set(lex_pol_fb.get("rejectAncestorConceptIds") or ()) | set(fb_cfg["rejectAncestorConceptIds"]))
                    priority_cids = [str(x) for x in (fb_cfg.get("priorityConceptIds") or []) if str(x)]
                    pre_masked = apply_pre_normalize_patterns(masked, lex_pol_fb.get("preNormalizePatterns"))
                    multi_target = str(lex_pol_fb.get("multiDistinctTargetConceptId") or "").strip()
                    split_re_gap = re.compile(r"^(?:\s|" + str(lex_pol_fb.get("multiSplitRegex") or r"[/／、,，;；+＋&＆与和及配拼撞]+") + r")+$")
                    allow_adj = bool(lex_pol_fb.get("detectConcatenatedMultiDistinct")) and bool(fb_cfg.get("allowAdjacentConcatMulti", True))
                    allow_standalone = bool(fb_cfg.get("allowStandaloneTokenScan"))
                    excl_toks = {
                        compiled.lexicon.normalize(str(x), attr_code=code)
                        for x in (fb_cfg.get("excludeStandaloneTokens") or [])
                        if str(x).strip()
                    }
                    tok_pol = {**lex_pol_fb, "allowSubstringScan": False}

                scanned_hits = compiled.lexicon._scan_clause_concepts(
                    code, pre_masked, category=branch_cat, policy=lex_pol_fb, max_hits=12
                )
                valid_hits: list[tuple[int, int, str, str]] = []
                if scanned_hits:
                    norm_masked_for_gap, norm_masked_spans = compiled.lexicon.normalize_with_spans(pre_masked, attr_code=code)
                    for pos_s, pos_e, scid, ssurf in scanned_hits:
                        verbatim_sp = ssurf
                        if 0 <= pos_s < pos_e <= len(norm_masked_spans):
                            o_s = norm_masked_spans[pos_s][0]
                            o_e = norm_masked_spans[pos_e - 1][1]
                            cand_sp = pre_masked[o_s:o_e].strip()
                            if cand_sp and cand_sp in ftxt:
                                verbatim_sp = cand_sp
                        if fb_exclude_res and any(rx.search(ssurf) or rx.search(verbatim_sp) for rx in fb_exclude_res):
                            continue
                        if fb_req_match_res and not any(rx.search(ssurf) or rx.search(verbatim_sp) for rx in fb_req_match_res):
                            continue
                        clabel = compiled.lexicon.concepts[scid].canonical_label
                        if exclude_secondary_set and normalize_alias_key(clabel) in exclude_secondary_set:
                            continue
                        probe = {"status": "ok", "source": "text", "sourceField": fk, "span": verbatim_sp, "value": clabel}
                        ok_ctx, _ = _check_part_and_local_context(
                            code, probe, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                        )
                        if ok_ctx:
                            valid_hits.append((pos_s, pos_e, scid, verbatim_sp))
                if valid_hits:
                    if multi_target and multi_target in compiled.lexicon.concepts and len(valid_hits) >= 2 and split_re_gap is not None:
                        for hi in range(len(valid_hits) - 1):
                            _, end_a, cid_a, surf_a = valid_hits[hi]
                            st_b, _, cid_b, surf_b = valid_hits[hi + 1]
                            if cid_a == cid_b:
                                continue
                            gap = norm_masked_for_gap[end_a:st_b]
                            if (gap and split_re_gap.fullmatch(gap)) or (gap == "" and allow_adj and len(surf_a) >= 2 and len(surf_b) >= 2):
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
                elif allow_standalone and not fb_req_match_res:
                    for raw_tok in _STANDALONE_TOK_SPLIT_RE.split(pre_masked):
                        tok = raw_tok.strip()
                        if not tok:
                            continue
                        if tok.isascii():
                            continue
                        tok_nk = compiled.lexicon.normalize(tok, attr_code=code)
                        if not tok_nk or tok_nk in excl_toks:
                            continue
                        if fb_exclude_res and any(rx.search(tok) for rx in fb_exclude_res):
                            continue
                        thit = compiled.lexicon.lookup(code, tok, category=branch_cat)
                        if not thit.matched:
                            thit = compiled.lexicon.resolve_phrase(code, tok, category=branch_cat, policy=tok_pol)
                        if not (thit.matched and thit.concept_id and thit.canonical_label):
                            continue
                        if not compiled.lexicon._hit_allowed_by_policy(thit, lex_pol_fb):
                            continue
                        if exclude_secondary_set and normalize_alias_key(thit.canonical_label) in exclude_secondary_set:
                            continue
                        probe = {"status": "ok", "source": "text", "sourceField": fk, "span": tok, "value": thit.canonical_label}
                        ok_ctx, _ = _check_part_and_local_context(
                            code, probe, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                        )
                        if ok_ctx:
                            found_fb = (thit.canonical_label, tok, fk)
                            break
            elif fb_mode == "brand_series_scan" and compiled.lexicon is not None and brand_cid:
                if cfb is not None:
                    min_slen = cfb.min_series_scan_len
                    min_ascii_slen = cfb.min_ascii_series_scan_len
                    excl_surfs: Any = cfb.exclude_scan_surfaces
                else:
                    min_slen = int(fb_cfg.get("minSeriesScanLen") or 2)
                    min_ascii_slen = int(fb_cfg.get("minAsciiSeriesScanLen") or 3)
                    excl_surfs = {
                        compiled.lexicon.normalize(str(x), attr_code=code)
                        for x in (fb_cfg.get("excludeScanSurfaces") or [])
                        if str(x).strip()
                    }
                norm_masked = compiled.lexicon.normalize(masked, attr_code=code)
                if not norm_masked:
                    continue
                bs_fc = compiled.lexicon.brand_scoped_series_first_char_index(brand_cid, category=branch_cat)
                cand_bs_ranked: list[tuple[int, str, str, str]] = []
                for ch in set(norm_masked):
                    bucket = bs_fc.get(ch)
                    if bucket:
                        for item in bucket:
                            if item[1] in norm_masked:
                                cand_bs_ranked.append(item)
                if not cand_bs_ranked:
                    continue
                cand_bs_ranked.sort(key=lambda x: x[0])
                norm_raw_fb = compiled.lexicon.normalize(fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt), attr_code=code)
                rej_keys = cp.reject_lexicon_attrs_keys if cp is not None else compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or [])
                lex_pol_s: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
                scope_codes_fb = [str(sc) for sc in (attr.get("scopeAttrCodes") or []) if str(sc).strip()]
                scope_surfs_fb = (
                    _collect_scope_attr_surfaces(
                        compiled, branch, field_texts, final_attrs, binding, scope_codes_fb, brand_cid, fold_fn=fold_fn
                    )
                    if scope_codes_fb and pcfg.get("rejectTextOnlyInScopeAttrSpan")
                    else ()
                )
                if scope_surfs_fb:
                    target_nks_fb = compiled.lexicon.brand_scoped_series_nks_set(brand_cid, category=branch_cat)
                    scope_spans_fb = _find_scope_attr_spans_in_norm_text(norm_masked, scope_surfs_fb, target_surfaces_norm=target_nks_fb)
                    raw_scope_spans_fb = (
                        _find_scope_attr_spans_in_norm_text(norm_raw_fb, scope_surfs_fb, target_surfaces_norm=target_nks_fb)
                        if norm_raw_fb
                        else []
                    )
                else:
                    scope_spans_fb = []
                    raw_scope_spans_fb = []
                for _rank, nk, surf, scid in cand_bs_ranked:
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
                    if lex_has_r65 and code == "series":
                        if compiled.lexicon.is_r65_non_series(
                            surf, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                        )[0] or compiled.lexicon.is_r65_non_series(
                            cand_label, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                        )[0]:
                            continue
                    gloss_fb = compiled.lexicon.resolve_latin_cjk_gloss(
                        code, cand_label, category=branch_cat, brand_concept_id=brand_cid, policy=lex_pol_s
                    )
                    if gloss_fb is not None and gloss_fb.matched and gloss_fb.canonical_label:
                        cand_label = gloss_fb.canonical_label
                    chk = _parse_slot_value(
                        attr, cand_label, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=fk, compiled_parse=cp
                    )
                    if chk["status"] == "ok" and chk.get("value"):
                        found_fb = (cand_label, surf, fk)
                        break
            elif fb_mode == "identifier_scan":
                if cfb is not None and cfb.token_re is not None:
                    tok_re = cfb.token_re
                    rej_tail_re = cfb.reject_trailing_ctx_re
                    min_scan_len = cfb.min_scan_len
                    min_mixed_len = cfb.min_mixed_scan_len
                    direction = cfb.scan_direction
                else:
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
                    cp.reject_lexicon_concept_attrs_keys
                    if cp is not None
                    else (
                        compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconConceptAttrs") or [])
                        if compiled.lexicon is not None and pcfg.get("rejectLexiconConceptAttrs")
                        else frozenset()
                    )
                )
                for m_tok in matches:
                    cand_tok = m_tok.group(1).strip("-_./")
                    if not cand_tok:
                        continue
                    after_ctx = masked[m_tok.end() : min(len(masked), m_tok.end() + 8)]
                    if rej_tail_re is not None and rej_tail_re.match(after_ctx):
                        continue
                    if not _DIGIT_RE.search(cand_tok):
                        continue
                    # Walk leftwards across immediately preceding valid space-separated code segments
                    # (e.g. "654321 AAA01" or "XX1234 Y00001 99999" when scanning right-to-left)
                    anchor_tok = cand_tok
                    anchor_start = m_tok.start(1)
                    if pcfg.get("extendSpaceCodeSegments"):
                        req_upper_l = bool(pcfg.get("spaceSegmentRequireUppercase", False))
                        max_left = int(pcfg.get("spaceSegmentMaxExtra") or 3)
                        if cp is not None:
                            seg_re_l = cp.space_segment_re or re.compile(r"^[A-Z0-9]{2,8}$")
                            rej_res_l = cp.space_segment_reject_res
                            rej_words_l: Any = cp.space_segment_reject_words
                            rej_lex_l: frozenset[str] = cp.space_segment_reject_lex_keys
                        else:
                            seg_re_l = re.compile(str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,8}$"))
                            rej_res_l = tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("spaceSegmentRejectPatterns") or []) if str(p).strip())
                            rej_words_l = {str(w).strip().casefold() for w in (pcfg.get("spaceSegmentRejectWords") or []) if str(w).strip()}
                            rej_lex_l = (
                                compiled.lexicon.attr_norm_keys(pcfg.get("spaceSegmentRejectLexiconAttrs") or [])
                                if compiled.lexicon is not None and pcfg.get("spaceSegmentRejectLexiconAttrs")
                                else frozenset()
                            )
                        steps_l = 0
                        while steps_l < max_left and anchor_start > 0:
                            prefix_slice = masked[:anchor_start]
                            m_prev = _PREV_SPACE_TOK_RE.search(prefix_slice)
                            if not m_prev:
                                break
                            ptok = m_prev.group(1)
                            if ptok.casefold() in rej_words_l:
                                break
                            if req_upper_l and any(ch.islower() for ch in ptok):
                                break
                            if not seg_re_l.fullmatch(ptok):
                                break
                            if rej_res_l and any(rx.search(ptok) for rx in rej_res_l):
                                break
                            if rej_lex_l and compiled.lexicon is not None and compiled.lexicon.normalize(ptok) in rej_lex_l:
                                break
                            anchor_tok = ptok
                            anchor_start = m_prev.start(1)
                            steps_l += 1
                    extended = _extend_unbroken_identifier_in_field(
                        anchor_tok, masked[anchor_start:], pcfg, compiled=compiled, branch_cat=branch_cat, compiled_parse=cp
                    )
                    chk = parse_identifier_value(extended, pcfg, from_structured=False, compiled_parse=cp)
                    if chk["status"] != "ok" or not chk.get("value"):
                        continue
                    val_id = str(chk["value"])
                    has_alpha_id = bool(_ALPHA_RE.search(val_id))
                    digit_cnt = sum(1 for ch in val_id if "0" <= ch <= "9")
                    is_multi_seg = " " in val_id or any(ch in val_id for ch in "-_./")
                    if len(val_id) < min_scan_len:
                        if not (has_alpha_id and digit_cnt >= 2 and len(val_id) >= min_mixed_len) and not is_multi_seg:
                            continue
                    if compiled.lexicon is not None and compiled.lexicon.is_open_value_attr(code):
                        if cp is not None:
                            ok_ov, _, _ = compiled.lexicon.validate_open_value(
                                code,
                                val_id,
                                strip_prefix_re=cp.open_strip_prefix_re,
                                strip_trailing_token_re=cp.open_strip_trailing_token_re,
                            )
                        else:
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
                            if len(on) >= 2 and _matches_prefix_or_suffix_short_num(val_loose, on):
                                collision = True
                                break
                    if collision:
                        continue
                    found_fb = (val_id, extended, fk)
                    break
            elif fb_mode == "measure_scan":
                m_res = (
                    cfb.measure_res
                    if cfb is not None
                    else tuple(re.compile(str(p), re.IGNORECASE) for p in (fb_cfg.get("measureRegexes") or []) if str(p).strip())
                )
                for mrx in m_res:
                    for mm in mrx.finditer(masked):
                        sp = mm.group(0).strip()
                        if not sp:
                            continue
                        if fb_exclude_res and any(rx.search(sp) for rx in fb_exclude_res):
                            continue
                        chk = parse_decimal_measure(sp, pcfg, compiled_parse=cp)
                        if chk["status"] == "ok" and chk.get("value"):
                            probe = {"status": "ok", "source": "text", "sourceField": fk, "span": sp, "value": str(chk["value"])}
                            ok_ctx, _ = _check_part_and_local_context(
                                code, probe, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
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
        cp = compiled_ap.get(code)
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        cfb = cp.fallback_scan if cp is not None else None

        # (a0) Secondary-structured override (e.g. secondary-part value in structured field overridden by primary value in text)
        if (
            cur_slot
            and cur_slot.get("status") == "ok"
            and cur_slot.get("isSecondaryStructured")
            and isinstance(fb_cfg, dict)
        ):
            sec_set: Any = (
                cp.secondary_structured_values
                if cp is not None
                else {normalize_alias_key(str(x)) for x in (pcfg.get("secondaryStructuredValues") or []) if str(x).strip()}
            )
            ov_fb = _run_fallback_scan_for_attr(attr, fb_cfg, exclude_secondary_set=sec_set, compiled_parse=cp, compiled_fb=cfb)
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
            cur_val_ref = cur_slot["value"]
            lex_pol: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
            use_lex_ref = compiled.lexicon is not None and not compiled.lexicon.is_open_value_attr(code)
            ref_ck = (code, cur_val_ref)
            cached_ref = branch.refine_cache.get(ref_ck)
            if cached_ref is None:
                is_coarse_now = is_coarse_value(cur_val_ref, pcfg, compiled_parse=cp)
                cand_children: list[str] = []
                s_norm = normalize_loose(cur_val_ref)
                s_norms_for_fam = {s_norm}
                cur_hit_cid: str | None = None
                desc_set: set[str] = set()
                if use_lex_ref and pcfg.get("refineViaLexiconHierarchy", True):
                    cur_hit = compiled.lexicon.resolve_phrase(code, cur_val_ref, category=branch_cat, policy=lex_pol)
                    if cur_hit.matched and cur_hit.concept_id:
                        cur_hit_cid = cur_hit.concept_id
                        if cur_hit.canonical_label:
                            s_norms_for_fam.add(normalize_loose(cur_hit.canonical_label))
                            if is_coarse_value(cur_hit.canonical_label, pcfg, compiled_parse=cp):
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
                            use_tail_chk = cp.lexicon_policy.enable_unique_child_tail_match if cp is not None else bool(lex_pol.get("enableUniqueChildTailMatch"))
                            if use_tail_chk:
                                for tnk, tsurf, tcid in compiled.lexicon.derived_unique_child_tails_for(code, category=branch_cat):
                                    if tcid in desc_set and normalize_loose(tsurf) not in s_norms_for_fam:
                                        cand_children.append(tsurf)
                if cp is not None:
                    for fh_l, ch_pairs in cp.refinement_families_norm:
                        if fh_l in s_norms_for_fam:
                            for cs, ch_l in ch_pairs:
                                if not cs or ch_l in s_norms_for_fam:
                                    continue
                                if use_lex_ref:
                                    ch_hit = compiled.lexicon.resolve_phrase(code, cs, category=branch_cat, policy=lex_pol)
                                    if not ch_hit.matched:
                                        continue
                                cand_children.append(cs)
                else:
                    families = pcfg.get("refinementFamilies") or {}
                    for fh, chs in families.items():
                        if normalize_loose(str(fh)) in s_norms_for_fam:
                            for ch in chs or []:
                                cs = nfkc_clean(ch)
                                if not cs or normalize_loose(cs) in s_norms_for_fam:
                                    continue
                                if use_lex_ref:
                                    ch_hit = compiled.lexicon.resolve_phrase(code, cs, category=branch_cat, policy=lex_pol)
                                    if not ch_hit.matched:
                                        continue
                                cand_children.append(cs)
                ordered_children_t = tuple(dict.fromkeys(cand_children))
                ordered_children_set = frozenset(ordered_children_t)
                by_fc_ref: dict[str, tuple[tuple[int, str], ...]] = {}
                seen_norm_base: frozenset[str] = frozenset()
                if is_coarse_now and ordered_children_t and use_lex_ref:
                    seen_nb: set[str] = set()
                    fc_tmp: dict[str, list[tuple[int, str]]] = {}
                    for vocab_rank, ch in enumerate(ordered_children_t):
                        ch_f = fold_fn(ch) if fold_fn is not None else ch
                        norm_ch = compiled.lexicon.normalize(ch_f, attr_code=code)
                        if not norm_ch or norm_ch in seen_nb:
                            continue
                        seen_nb.add(norm_ch)
                        fc_tmp.setdefault(norm_ch[0], []).append((vocab_rank, norm_ch))
                    by_fc_ref = {c: tuple(v) for c, v in fc_tmp.items()}
                    seen_norm_base = frozenset(seen_nb)
                cached_ref = (is_coarse_now, cur_hit_cid, ordered_children_t, ordered_children_set, by_fc_ref, seen_norm_base)
                if len(branch.refine_cache) < 512:
                    branch.refine_cache[ref_ck] = cached_ref

            is_coarse_now, cur_hit_cid, ordered_children, ordered_children_set, by_fc_ref, seen_norm_base = cached_ref
            if is_coarse_now and ordered_children:
                matched_ref: tuple[str, str, str] | None = None
                refine_mask_cfg = fb_cfg if isinstance(fb_cfg, dict) else {}
                refine_mask_c = cfb.mask_cfg if cfb is not None else None
                if cp is not None:
                    prefer_desc_ref = cp.lexicon_policy.prefer_most_specific_among_related
                    use_tail_ref = cp.lexicon_policy.enable_unique_child_tail_match
                    neg_suf_ref = cp.lexicon_policy.negative_suffix_res
                    neg_pre_ref = cp.lexicon_policy.negative_prefix_res
                    pre_norm_ref = cp.lexicon_policy.pre_normalize_patterns
                else:
                    prefer_desc_ref = bool(lex_pol.get("preferMostSpecificAmongRelated", True))
                    use_tail_ref = bool(lex_pol.get("enableUniqueChildTailMatch", False))
                    neg_suf_ref = tuple(re.compile(str(p), re.IGNORECASE) for p in (lex_pol.get("negativeSuffixPatterns") or ()) if str(p).strip())
                    neg_pre_ref = tuple(re.compile(str(p), re.IGNORECASE) for p in (lex_pol.get("negativePrefixPatterns") or ()) if str(p).strip())
                    pre_norm_ref = ()
                for rf in refine_fields:
                    ftxt = field_texts.get(rf, "")
                    if not ftxt:
                        continue
                    clean_ft = (
                        _mask_text_for_scan(ftxt, refine_mask_cfg, compiled_mask=refine_mask_c)
                        if refine_mask_cfg
                        else (fold_fn(nfkc_clean(ftxt)) if fold_fn is not None else nfkc_clean(ftxt))
                    )
                    if cp is not None:
                        if pre_norm_ref:
                            clean_ft = apply_pre_normalize_patterns(clean_ft, None, compiled_pairs=pre_norm_ref)
                    elif lex_pol.get("preNormalizePatterns"):
                        clean_ft = apply_pre_normalize_patterns(clean_ft, lex_pol.get("preNormalizePatterns"))
                    # Use R9.1 whitespace-normalized matching with verbatim span provenance when lexicon is active
                    field_matches: list[tuple[int, int, int, str, str, str | None]] = []
                    if use_lex_ref:
                        norm_ft_fast = compiled.lexicon.normalize(clean_ft, attr_code=code)
                        if not norm_ft_fast:
                            continue
                        present_children: list[tuple[int, str]] = []
                        for ch_f0 in set(norm_ft_fast):
                            bucket = by_fc_ref.get(ch_f0)
                            if bucket:
                                for item in bucket:
                                    if item[1] in norm_ft_fast:
                                        present_children.append(item)
                        if use_tail_ref and cur_hit_cid:
                            seen_ec_dyn: set[str] = set()
                            seen_norm_dyn: set[str] = set()
                            next_rank = len(ordered_children)
                            for tok in _TAIL_TOK_SPLIT_RE.split(clean_ft):
                                tok_c = tok.strip()
                                if len(tok_c) < 3 or tok_c in ordered_children_set or tok_c in seen_ec_dyn:
                                    continue
                                thit = compiled.lexicon._lookup_unique_child_tail(code, tok_c, category=branch_cat, policy=lex_pol)
                                if thit is not None and thit.matched and thit.concept_id and compiled.lexicon.is_descendant(thit.concept_id, cur_hit_cid):
                                    seen_ec_dyn.add(tok_c)
                                    tok_f = fold_fn(tok_c) if fold_fn is not None else tok_c
                                    norm_tok = compiled.lexicon.normalize(tok_f, attr_code=code)
                                    if norm_tok and norm_tok not in seen_norm_base and norm_tok not in seen_norm_dyn:
                                        seen_norm_dyn.add(norm_tok)
                                        if norm_tok in norm_ft_fast:
                                            present_children.append((next_rank, norm_tok))
                                    next_rank += 1
                        if not present_children:
                            continue
                        present_children.sort(key=lambda x: x[0])
                        norm_ft, orig_spans = compiled.lexicon.normalize_with_spans(clean_ft, attr_code=code)
                        if not norm_ft:
                            continue
                        for vocab_rank, norm_ch in present_children:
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
                                    attr, matched_text, compiled, branch_cat=branch_cat, span=matched_text, source_field=rf, compiled_parse=cp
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
                                    code, probe_slot, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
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
                                    attr, matched_text, compiled, branch_cat=branch_cat, span=matched_text, source_field=rf, compiled_parse=cp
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
                                    code, probe_slot, attr, field_texts, all_listing_text, desc_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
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
        lex_pol_a2: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
        pref_enc_a2 = cp.lexicon_policy.prefer_longer_enclosing_surface if cp is not None else bool(lex_pol_a2.get("preferLongerEnclosingSurface"))
        if (
            compiled.lexicon is not None
            and not compiled.lexicon.is_open_value_attr(code)
            and pref_enc_a2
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
                cur_val_str = str(cur_slot["value"])
                if cp is not None:
                    is_single_item = (
                        len([c for c in cp.lexicon_policy.clause_split_re.split(cur_val_str) if c.strip()]) <= 1
                        and len([s for s in cp.lexicon_policy.sub_split_re.split(cur_val_str) if s.strip()]) <= 1
                    )
                else:
                    clause_split_a2 = str(lex_pol_a2.get("clauseSplitRegex") or r"[,，;；。\n]+")
                    sub_split_a2 = str(lex_pol_a2.get("subSplitRegex") or r"[/／、+＋及与和配-]+")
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
                encl_mask_c = cfb.mask_cfg if cfb is not None else None
                target_surf_a2 = str(cur_slot.get("span") or cur_slot["value"]) if src_kind == "text" else str(cur_slot["value"])
                cur_hit_a2 = compiled.lexicon.resolve_phrase(code, cur_slot["value"], category=branch_cat, policy=lex_pol_a2)
                for fk_a2 in check_fks_a2:
                    ftxt_a2 = field_texts.get(fk_a2, "")
                    if not ftxt_a2:
                        continue
                    masked_a2 = (
                        _mask_text_for_scan(ftxt_a2, encl_mask_cfg, compiled_mask=encl_mask_c)
                        if encl_mask_cfg
                        else (fold_fn(nfkc_clean(ftxt_a2)) if fold_fn is not None else nfkc_clean(ftxt_a2))
                    )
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
                            code, probe_enc, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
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
        if ((cp is not None and cp.unverifiable_detect_patterns) or (cp is None and pcfg.get("unverifiableDetectPatterns"))) and (not cur_slot or cur_slot.get("status") == "missing"):
            detect_fields = [str(f) for f in (pcfg.get("unverifiableDetectFields") or desc_fields_ordered or ["title"]) if str(f)]
            u_res = cp.unverifiable_detect_patterns if cp is not None else tuple(re.compile(str(p), re.IGNORECASE) for p in (pcfg.get("unverifiableDetectPatterns") or []) if str(p).strip())
            for dfk in detect_fields:
                dft = field_texts.get(dfk, "")
                if not dft:
                    continue
                folded_dft = fold_fn(nfkc_clean(dft)) if fold_fn is not None else nfkc_clean(dft)
                for urx in u_res:
                    m_u = urx.search(folded_dft)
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
                dl_hit = _find_delimited_list_first(attr, dl_cfg, compiled_parse=cp)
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
        fb_mode_now = cfb.mode if cfb is not None else (str(fb_cfg.get("mode") or "coarse_rules").strip().lower() if isinstance(fb_cfg, dict) else "")
        if fb_mode_now == "brand_series_scan" or pcfg.get("detectSeriesConflictWithText"):
            deferred_series_attrs.append(attr)
        elif fb_mode_now == "identifier_scan":
            deferred_identifier_attrs.append(attr)
        elif isinstance(fb_cfg, dict) and fb_cfg.get("deferAfterPrimary"):
            deferred_primary_attrs.append(attr)
        elif isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg, compiled_parse=cp, compiled_fb=cfb)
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
        cp = compiled_ap.get(code)
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        cfb = cp.fallback_scan if cp is not None else None

        # B0: Pre-validate text-sourced scoped entity slot against lexicon (including R6.2 CJK-gloss strip) so OOV
        # fragments (e.g. a lone sub-entity token or unstripped descriptive phrase) can be recovered by B1 + B2.
        if (
            compiled.lexicon is not None
            and cur_slot
            and cur_slot.get("status") == "ok"
            and cur_slot.get("source") == "text"
        ):
            b0_oovs: list[dict[str, Any]] = []
            probe_norm = _normalize_slot_with_lexicon(
                compiled, branch_cat, attr, dict(cur_slot), brand_cid=brand_cid, compiled_parse=cp, oov_out=b0_oovs
            )
            if probe_norm.get("status") == "ok":
                final_attrs[code] = probe_norm
                cur_slot = probe_norm
            else:
                if b0_oovs:
                    staged_early_oovs.append((code, attr, dict(cur_slot), b0_oovs))
                final_attrs[code] = _make_missing_slot(code, reason=probe_norm.get("abstainReason"))
                cur_slot = final_attrs[code]

        # B1: Brand-scoped fallback scan when missing
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg, compiled_parse=cp, compiled_fb=cfb)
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
            cur_norm_probe = _normalize_slot_with_lexicon(compiled, branch_cat, attr, dict(cur_slot), brand_cid=brand_cid, compiled_parse=cp)
            cur_cid = cur_norm_probe.get("conceptId") if cur_norm_probe.get("status") == "ok" else None
            if cur_cid:
                cur_ent = compiled.lexicon.concepts.get(cur_cid)
                check_fields = [str(f) for f in (pcfg.get("conflictCheckFields") or desc_fields_ordered or ["title"]) if str(f)]
                combined_desc = " ".join(field_texts.get(cf, "") for cf in check_fields if field_texts.get(cf))
                masked_desc = _mask_text_for_scan(combined_desc, fb_cfg, compiled_mask=(cfb.mask_cfg if cfb is not None else None)) if isinstance(fb_cfg, dict) else combined_desc
                norm_desc = compiled.lexicon.normalize(combined_desc, attr_code=code)
                norm_masked_desc = compiled.lexicon.normalize(masked_desc, attr_code=code)
                if norm_desc:
                    cur_in_desc = False
                    cur_matched_nk = ""
                    lex_pol_s: Any = cp.lexicon_policy if cp is not None else dict(pcfg.get("lexiconResolvePolicy") or {})
                    gloss_sfxs_norm: Any = (
                        cp.gloss_sfxs_norm_for_series
                        if cp is not None
                        else [
                            compiled.lexicon.normalize(str(x), attr_code=code)
                            for x in (lex_pol_s.get("glossStripSuffixes") or pcfg.get("splitSubSeriesCueSuffixes") or [])
                            if str(x).strip()
                        ]
                    )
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

                    min_ascii_slen = cfb.min_ascii_series_scan_len if cfb is not None else (int(fb_cfg.get("minAsciiSeriesScanLen") or 3) if isinstance(fb_cfg, dict) else 3)
                    excl_surfs: Any = (
                        cfb.exclude_scan_surfaces
                        if cfb is not None
                        else (
                            {compiled.lexicon.normalize(str(x), attr_code=code) for x in (fb_cfg.get("excludeScanSurfaces") or []) if str(x).strip()}
                            if isinstance(fb_cfg, dict)
                            else set()
                        )
                    )
                    rej_keys = cp.reject_lexicon_attrs_keys if cp is not None else compiled.lexicon.attr_norm_keys(pcfg.get("rejectLexiconAttrs") or [])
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
                    target_nks_b = (
                        compiled.lexicon.brand_scoped_series_nks_set(brand_cid, category=branch_cat)
                        if scope_surfs_b
                        else frozenset()
                    )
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
                        bs_fc_b2a = compiled.lexicon.brand_scoped_series_first_char_index(brand_cid, category=branch_cat)
                        cand_b2a: list[tuple[int, str, str, str]] = []
                        min_b2a_len = len(cur_matched_nk)
                        for ch in set(norm_desc):
                            bucket = bs_fc_b2a.get(ch)
                            if bucket:
                                for item in bucket:
                                    nk_i = item[1]
                                    if len(nk_i) > min_b2a_len and cur_matched_nk in nk_i and nk_i in norm_desc:
                                        cand_b2a.append(item)
                        cand_b2a.sort(key=lambda x: x[0])
                        for _rank, nk, surf, other_cid in cand_b2a:
                            if other_cid == cur_cid or nk in rej_keys or nk in excl_surfs:
                                continue
                            other_ent = compiled.lexicon.concepts.get(other_cid)
                            other_lbl = other_ent.canonical_label if other_ent else surf
                            if lex_has_r65 and code == "series":
                                if compiled.lexicon.is_r65_non_series(
                                    surf, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0] or compiled.lexicon.is_r65_non_series(
                                    other_lbl, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0]:
                                    continue
                            if not cur_has_cjk and has_cjk(other_lbl) and _LATIN_THEN_CJK_RE.fullmatch(other_lbl.strip()):
                                continue
                            c_pos = nk.find(cur_matched_nk)
                            c_end = c_pos + len(cur_matched_nk)
                            if not _ascii_boundary_ok(nk, c_pos, c_end):
                                continue
                            if not _has_occurrence_outside_spans(norm_desc, nk, desc_scope_spans):
                                continue
                            chk_sub = _parse_slot_value(
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else "", compiled_parse=cp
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
                        if cp is not None:
                            sub_rej_keys: Any = cp.split_sub_series_reject_lex_keys
                            sub_generic_excl: Any = cp.split_sub_series_generic_exclude
                            sub_cue_sfxs: Any = cp.split_sub_series_cue_suffixes_norm
                            prep_re = cp.split_sub_series_skip_prefix_re or re.compile(
                                r"^(?:de|du|des|di|da|by|of|for|x|&|\+|and|the|a|an|in|on|at|to|from|par|pour|en|au|aux)\b",
                                re.IGNORECASE,
                            )
                        else:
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
                            prep_re = re.compile(
                                str(
                                    pcfg.get("splitSubSeriesSkipPrefixRegex")
                                    or r"^(?:de|du|des|di|da|by|of|for|x|&|\+|and|the|a|an|in|on|at|to|from|par|pour|en|au|aux)\b"
                                ),
                                re.IGNORECASE,
                            )
                        brand_surfs_norm = {
                            bn for bn in compiled.lexicon.brand_surfaces_norm_for(brand_cid) if len(bn) >= 3
                        }
                        min_sub_ascii = int(pcfg.get("splitSubSeriesMinAsciiLen") or 4)
                        min_sub_cjk = int(pcfg.get("splitSubSeriesMinCjkLen") or 2)
                        sorted_parent_nks = sorted(cur_parent_nks, key=lambda s: (-len(s), s))
                        parent_prefixes = tuple(p + " " for p in sorted_parent_nks)
                        bs_fw = compiled.lexicon.brand_scoped_series_first_word_index(brand_cid, category=branch_cat)
                        cand_b2b: list[tuple[int, str, str, str]] = []
                        seen_fw: set[str] = set()
                        for p_nk in sorted_parent_nks:
                            fw = p_nk.split(" ", 1)[0]
                            if fw in seen_fw:
                                continue
                            seen_fw.add(fw)
                            bucket = bs_fw.get(fw)
                            if bucket:
                                for item in bucket:
                                    if item[1].startswith(parent_prefixes):
                                        cand_b2b.append(item)
                        cand_b2b.sort(key=lambda x: x[0])
                        for _rank, nk, surf, other_cid in cand_b2b:
                            if other_cid == cur_cid:
                                continue
                            other_ent = compiled.lexicon.concepts.get(other_cid)
                            other_lbl = other_ent.canonical_label if other_ent else surf
                            if lex_has_r65 and code == "series":
                                if compiled.lexicon.is_r65_non_series(
                                    surf, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0] or compiled.lexicon.is_r65_non_series(
                                    other_lbl, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0]:
                                    continue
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
                            if rem not in norm_masked_desc:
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
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else "", compiled_parse=cp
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
                        bs_fc_b = compiled.lexicon.brand_scoped_series_first_char_index(brand_cid, category=branch_cat)
                        cand_b3: list[tuple[int, str, str, str]] = []
                        for ch in set(norm_masked_desc):
                            bucket = bs_fc_b.get(ch)
                            if bucket:
                                for item in bucket:
                                    if item[1] in norm_masked_desc:
                                        cand_b3.append(item)
                        cand_b3.sort(key=lambda x: x[0])
                        has_gloss_s = (
                            bool(cp.lexicon_policy.prefer_latin_over_cjk_gloss_mode or cp.lexicon_policy.strip_trailing_cjk_gloss_on_oov)
                            if cp is not None
                            else bool(lex_pol_s.get("preferLatinOverCjkGlossMode") or lex_pol_s.get("stripTrailingCjkGlossOnOov"))
                        )
                        for _rank, nk, surf, other_cid in cand_b3:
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
                            if lex_has_r65 and code == "series":
                                if compiled.lexicon.is_r65_non_series(
                                    surf, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0] or compiled.lexicon.is_r65_non_series(
                                    other_lbl, brand_concept_id=brand_cid, parse_cfg=pcfg, compiled_parse=cp, unknown_sentinels=compiled.unknown_sentinels, fold_fn=fold_fn
                                )[0]:
                                    continue
                            # Skip when `other` is a `<Latin><CJK>` gloss of `cur` or shares a parent/sub-entity prefix
                            if has_gloss_s:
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
                                attr, other_lbl, compiled, branch_cat=branch_cat, brand_cid=brand_cid, span=surf, source_field=check_fields[0] if check_fields else "", compiled_parse=cp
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
        cp = compiled_ap.get(code)
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg, compiled_parse=cp, compiled_fb=(cp.fallback_scan if cp is not None else None))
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
        cp = compiled_ap.get(code)
        cur_slot = final_attrs.get(code)
        fb_cfg = pcfg.get("fallbackScan")
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") == "missing"):
            found_fb = _run_fallback_scan_for_attr(attr, fb_cfg, compiled_parse=cp, compiled_fb=(cp.fallback_scan if cp is not None else None))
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

    def _record_grounded_oov_entries(
        attr_code_o: str,
        attr_obj_o: dict[str, Any],
        orig_slot_o: dict[str, Any],
        raw_entries_o: list[dict[str, Any]],
        *,
        reverted_to_structured: bool = False,
        brand_cid_o: str | None = None,
        brand_val_o: str | None = None,
    ) -> None:
        if not raw_entries_o or compiled.lexicon is None:
            return
        src_field_o = str(orig_slot_o.get("sourceField") or "").strip()
        src_kind_o = str(orig_slot_o.get("source") or "text").strip()
        part_o = str((attr_obj_o.get("parseConfig") or {}).get("part") or "primary").strip() or "primary"
        for re_item in raw_entries_o:
            raw_v_o = str(re_item.get("rawValue") or "").strip()
            sp_hint_o = str(re_item.get("spanHint") or raw_v_o).strip()
            if not raw_v_o:
                continue
            norm_surf_o = compiled.lexicon.normalize(raw_v_o, attr_code=attr_code_o)
            if not norm_surf_o or norm_surf_o in compiled.lexicon.placeholders:
                continue
            if lex_has_r65 and attr_code_o == "series":
                if compiled.lexicon.is_r65_non_series(
                    raw_v_o,
                    brand_concept_id=brand_cid_o,
                    parse_cfg=attr_obj_o.get("parseConfig") or {},
                    compiled_parse=compiled_ap.get(attr_code_o),
                    unknown_sentinels=compiled.unknown_sentinels,
                    fold_fn=fold_fn,
                )[0]:
                    continue
            # Require verbatim grounding in the declared field (or same-record field for structured)
            grounded_o, matched_fk_o, _, _ = verify_span_in_fields(
                sp_hint_o, src_field_o, field_texts, allow_fallback=False, fold_fn=fold_fn
            )
            if not grounded_o and raw_v_o != sp_hint_o:
                grounded_o, matched_fk_o, _, _ = verify_span_in_fields(
                    raw_v_o, src_field_o, field_texts, allow_fallback=False, fold_fn=fold_fn
                )
            if not grounded_o:
                continue
            eff_fk_o = matched_fk_o or src_field_o
            verbatim_o, span_cp_o = _recover_verbatim_span_in_field(
                sp_hint_o if sp_hint_o else raw_v_o,
                eff_fk_o,
                field_texts,
                compiled.lexicon,
                attr_code=attr_code_o,
            )
            if span_cp_o is None and raw_v_o != sp_hint_o:
                verbatim_o, span_cp_o = _recover_verbatim_span_in_field(
                    raw_v_o,
                    eff_fk_o,
                    field_texts,
                    compiled.lexicon,
                    attr_code=attr_code_o,
                )
            dedup_k = (attr_code_o, eff_fk_o, norm_surf_o)
            if dedup_k in oov_seen_keys:
                continue
            oov_seen_keys.add(dedup_k)
            oov_evidences.append(
                {
                    "attrCode": attr_code_o,
                    "rawValue": raw_v_o,
                    "normalizedSurface": norm_surf_o,
                    "span": verbatim_o,
                    "source": src_kind_o,
                    "sourceField": eff_fk_o,
                    "spanCodepoints": span_cp_o,
                    "part": part_o,
                    "brandConceptId": brand_cid_o,
                    "brandValue": brand_val_o,
                    "missReason": str(re_item.get("missReason") or "lexicon_oov"),
                    "revertedToStructured": bool(reverted_to_structured),
                    "isMultiAtom": bool(re_item.get("isMultiAtom", False)),
                }
            )

    brand_slot_p3 = final_attrs.get("brand")
    brand_val_p3 = (
        str(brand_slot_p3.get("value") or "").strip() or None
        if isinstance(brand_slot_p3, dict) and brand_slot_p3.get("status") == "ok"
        else None
    )

    # Post-pass 3 (FINAL HARD GATE): part/local/cross-span context guards + public-lexicon normalization + re-derivation + trailing-slot override
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        cp = compiled_ap.get(code)
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok":
            continue
        ok_ctx, ctx_reason = _check_part_and_local_context(
            code, slot, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
        )
        if ok_ctx and (exception := _visual_exception(code, slot)):
            ok_ctx, ctx_reason = False, exception
        if not ok_ctx:
            audit_warnings.append({"attr": code, "reason": ctx_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, ctx_reason)
            continue
        ok_xspan, xspan_reason = _check_cross_attr_span_exclusion(slot, attr, final_attrs, field_texts, fold_fn=fold_fn, compiled_parse=cp)
        if not ok_xspan:
            audit_warnings.append({"attr": code, "reason": xspan_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, xspan_reason)
            continue
        ok_scope, scope_reason = _check_scope_attr_span_guard(
            code, slot, attr, compiled, branch, field_texts, final_attrs, binding, brand_cid, fold_fn=fold_fn
        )
        if not ok_scope:
            audit_warnings.append({"attr": code, "reason": scope_reason, "value": slot.get("value"), "span": slot.get("span")})
            final_attrs[code] = _reject_slot(code, slot, scope_reason)
            continue
        slot_oovs: list[dict[str, Any]] = []
        norm_slot = _normalize_slot_with_lexicon(
            compiled, branch_cat, attr, slot, brand_cid=brand_cid, compiled_parse=cp, oov_out=slot_oovs
        )
        if norm_slot.get("status") != "ok":
            if visual:
                visual.rejected(code, slot.get("sourceField", ""), slot.get("span", ""), norm_slot.get("abstainReason"))
            # If a text/refined value failed lexicon normalization, fall back to a valid structured candidate when available
            cand_fb = candidates.get(code)
            if cand_fb and slot.get("source") != "structured" and cand_fb.get("status") == "ok":
                fb_r65_blocked = False
                if lex_has_r65 and code == "series":
                    for ftxt_c in (cand_fb.get("value"), cand_fb.get("rawValue"), cand_fb.get("span")):
                        if isinstance(ftxt_c, str) and ftxt_c.strip():
                            if compiled.lexicon.is_r65_non_series(
                                ftxt_c,
                                brand_concept_id=brand_cid,
                                parse_cfg=attr.get("parseConfig") or {},
                                compiled_parse=cp,
                                unknown_sentinels=compiled.unknown_sentinels,
                                fold_fn=fold_fn,
                            )[0]:
                                fb_r65_blocked = True
                                break
                if not fb_r65_blocked:
                    fb_copy = {k: v for k, v in cand_fb.items() if k != "locked"}
                    ok_fb_ctx, _ = _check_part_and_local_context(
                        code, fb_copy, attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=cp, folded_all_listing=folded_all_listing
                    )
                    if ok_fb_ctx:
                        fb_norm = _normalize_slot_with_lexicon(compiled, branch_cat, attr, fb_copy, brand_cid=brand_cid, compiled_parse=cp)
                        if fb_norm.get("status") == "ok":
                            if slot_oovs:
                                _record_grounded_oov_entries(
                                    code, attr, slot, slot_oovs, reverted_to_structured=True, brand_cid_o=brand_cid, brand_val_o=brand_val_p3
                                )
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
            if slot_oovs:
                _record_grounded_oov_entries(
                    code, attr, slot, slot_oovs, reverted_to_structured=False, brand_cid_o=brand_cid, brand_val_o=brand_val_p3
                )
            audit_warnings.append(
                {"attr": code, "reason": norm_slot.get("abstainReason"), "value": slot.get("value")}
            )
        elif slot_oovs:
            # Multi-value slot partially succeeded while some OOV atoms were dropped -> preserve dropped atom evidences!
            _record_grounded_oov_entries(
                code, attr, slot, slot_oovs, reverted_to_structured=False, brand_cid_o=brand_cid, brand_val_o=brand_val_p3
            )
        final_attrs[code] = norm_slot

    # Validate staged early OOV probes (e.g. B0 text-series probes) against final hard guards before recording
    if staged_early_oovs:
        brand_cid_final = _resolve_brand_concept_id(compiled, branch_cat, final_attrs)
        brand_slot_fin = final_attrs.get("brand")
        brand_val_fin = (
            str(brand_slot_fin.get("value") or "").strip() or None
            if isinstance(brand_slot_fin, dict) and brand_slot_fin.get("status") == "ok"
            else None
        )
        for s_code, s_attr, s_slot, s_oovs in staged_early_oovs:
            cur_fin = final_attrs.get(s_code)
            if cur_fin and cur_fin.get("status") == "unverifiable":
                continue
            s_cp = compiled_ap.get(s_code)
            ok_s_ctx, _ = _check_part_and_local_context(
                s_code, s_slot, s_attr, field_texts, all_listing_text, text_ctx_fields, fold_fn=fold_fn, compiled_parse=s_cp, folded_all_listing=folded_all_listing
            )
            if not ok_s_ctx:
                continue
            ok_s_xspan, _ = _check_cross_attr_span_exclusion(s_slot, s_attr, final_attrs, field_texts, fold_fn=fold_fn, compiled_parse=s_cp)
            if not ok_s_xspan:
                continue
            ok_s_scope, _ = _check_scope_attr_span_guard(
                s_code, s_slot, s_attr, compiled, branch, field_texts, final_attrs, binding, brand_cid_final, fold_fn=fold_fn
            )
            if not ok_s_scope:
                continue
            _record_grounded_oov_entries(
                s_code,
                s_attr,
                s_slot,
                s_oovs,
                reverted_to_structured=bool(cur_fin and cur_fin.get("status") == "ok"),
                brand_cid_o=brand_cid_final,
                brand_val_o=brand_val_fin,
            )

    # Re-run deterministic derivations (e.g. metal -> material / color) after fallback & lexicon normalization
    _run_derivations_and_coarse_canon()
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cp = compiled_ap.get(code)
        slot = final_attrs.get(code)
        if slot and slot.get("status") == "ok" and (
            slot.get("source") == "derived"
            or (
                not slot.get("conceptId")
                and compiled.lexicon is not None
                and not compiled.lexicon.is_open_value_attr(code)
            )
        ):
            final_attrs[code] = _normalize_slot_with_lexicon(compiled, branch_cat, attr, slot, brand_cid=brand_cid, compiled_parse=cp)

        # Declarative trailing-slot override (e.g. 2026-12-13 ruling: multicolor in description + single color in trailing color slot)
        ts_cfg = pcfg.get("trailingSlotOverride")
        if isinstance(ts_cfg, dict) and compiled.lexicon is not None:
            cts = cp.trailing_slot_override if cp is not None else None
            cur = final_attrs.get(code)
            cur_cid = cur.get("conceptId") if (cur and cur.get("status") == "ok") else None
            trigger_cids: Any = cts.trigger_cids if cts is not None else {str(c).strip() for c in (ts_cfg.get("triggerConceptIds") or []) if str(c).strip()}
            should_check = (cur is None or cur.get("status") != "ok") or (cur_cid in trigger_cids)
            if should_check:
                lookup_pol: Any = cts.lookup_policy if cts is not None else {**dict(pcfg.get("lexiconResolvePolicy") or {}), "allowSubstringScan": False}
                ts_fields: Any = cts.fields if cts is not None else (ts_cfg.get("fields") or ["title"])
                for tfk in ts_fields:
                    ftxt = field_texts.get(str(tfk), "")
                    if not ftxt:
                        continue
                    ov = resolve_trailing_slot_override(
                        ftxt,
                        ts_cfg,
                        lambda tok, _c=code, _p=lookup_pol: compiled.lexicon.resolve_phrase(
                            _c, tok, category=branch_cat, policy=_p
                        ),
                        fold_fn=fold_fn,
                        compiled_override=cts,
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

    if lex_has_r65 and oov_evidences and compiled.lexicon is not None:
        final_b_slot = final_attrs.get("brand")
        final_b_cid = (
            str(final_b_slot.get("conceptId") or "").strip() or None
            if isinstance(final_b_slot, dict) and final_b_slot.get("status") == "ok"
            else brand_cid
        )
        series_attr_end = next((a for a in branch.effective_attrs if str(a.get("code")) == "series"), None)
        if series_attr_end is not None:
            s_pcfg_end = series_attr_end.get("parseConfig") or {}
            s_cp_end = compiled_ap.get("series")
            oov_evidences = [
                ev
                for ev in oov_evidences
                if not (
                    isinstance(ev, dict)
                    and str(ev.get("attrCode") or "") == "series"
                    and (
                        compiled.lexicon.is_r65_non_series(
                            str(ev.get("rawValue") or ev.get("span") or "").strip(),
                            brand_concept_id=final_b_cid,
                            parse_cfg=s_pcfg_end,
                            compiled_parse=s_cp_end,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=fold_fn,
                        )[0]
                        or compiled.lexicon.is_r65_non_series(
                            str(ev.get("normalizedSurface") or "").strip(),
                            brand_concept_id=final_b_cid,
                            parse_cfg=s_pcfg_end,
                            compiled_parse=s_cp_end,
                            unknown_sentinels=compiled.unknown_sentinels,
                            fold_fn=fold_fn,
                        )[0]
                    )
                )
            ]

    return {
        "attributes": final_attrs,
        "oovEvidences": oov_evidences,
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
            **({"visualEvidence": visual.finish(final_attrs, oov_evidences)} if visual else {}),
        },
    }
