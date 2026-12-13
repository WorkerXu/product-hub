"""Deterministic, domain-agnostic V4 parsers, span grounders, and value validators.

Zero hardcoded product categories, brands, materials, or style terms: all rules,
unit tables, refinement families, negative evidence tokens, and derivation maps
are supplied strictly by the compiled V4 profile configuration.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any
import unicodedata

from product_intel.parsers import normalize_alias_key
from product_intel.v4_compiled_rules import (
    CompiledAttrParse,
    CompiledCoarseRule,
    CompiledNarrativeRule,
    CompiledTrailingSlotOverride,
)


_SPACE_RE = re.compile(r"\s+")
_NON_ALNUM_CJK_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")
_QUOTE_CHARS = "「」『』《》【】\"'“”‘’"
_TRAILING_BALANCED_PAREN_RE = re.compile(r"\s*[\(（][^\)）]{1,48}[\)）]\s*$")
_TRAILING_OPEN_PAREN_RE = re.compile(r"\s*[\(（\[【][^\)）\]】]*$")
_BILINGUAL_SPLIT_RE = re.compile(r"\s*[/|｜()（）【】\[\]]+\s*")
_AXIS_SEP_RE = re.compile(r"\s*(?:[×xX*＊]|by)\s*", re.IGNORECASE)
_NUM_UNIT_RE = re.compile(
    r"(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>[a-zA-Z\u4e00-\u9fff%°℃℉]*)"
)
_MIXED_FRAC_RE = re.compile(r"(?<!\d)(\d+)\s+(\d+)\s*/\s*(\d+)(?!\d)")
_SLASH_RANGE_NUM_RE = re.compile(r"(?<!\d)\d+(?:\.\d+)?\s*[/／]\s*\d+(?:\.\d+)?(?!\d)")
_STRICT_NUM_RE = re.compile(r"^\d+(?:,\d{3})*(?:\.\d+)?$")
_LEADING_CJK_CODE_PREFIX_RE = re.compile(r"^[\u4e00-\u9fff\s·•:：/／]+(?=[A-Za-z0-9])")
_TRAILING_CJK_AFTER_CODE_RE = re.compile(r"(?<=[A-Za-z0-9])[\u4e00-\u9fff]+$")
_TEXT_CODE_SHORT_NUM_ALPHA_RE = re.compile(r"^\d{1,2}[A-Za-z][a-z]{2,}$")
_TEXT_CODE_ALPHA_SHORT_NUM_RE = re.compile(r"^[A-Z][a-z]{2,}\d{1,2}$")
_TEXT_CODE_SHORT_UPPER_NUM_RE = re.compile(r"^[A-Z]{1,3}\s+\d{1,2}$")
_ALL_CAPS_CODE_RE = re.compile(r"^[A-Z]{6,20}$")
_SPAN_MULTI_SPLIT_RE = re.compile(r"[\s,，、;；/|｜+＋]+")
_SLASH_SPLIT_RE = re.compile(r"[/／]+")
_PARENT_REM_GUARD_RE = re.compile(r"^(?:[&×+]|(?:x|de|by|par|of|pour)\s)", re.IGNORECASE)


def apply_pre_normalize_patterns(
    text: str,
    patterns: list[dict[str, Any]] | None,
    *,
    compiled_pairs: tuple[tuple[re.Pattern[str], str], ...] | None = None,
) -> str:
    """Apply declarative regex replacement pairs in order (domain-agnostic)."""
    if not text:
        return text
    if compiled_pairs is not None:
        if not compiled_pairs:
            return text
        out = text
        for rx, repl in compiled_pairs:
            out = rx.sub(repl, out)
        return out
    if not patterns:
        return text
    out = text
    for rule in patterns:
        if not isinstance(rule, dict):
            continue
        pat = str(rule.get("pattern") or "")
        if not pat:
            continue
        repl = str(rule.get("replacement") if rule.get("replacement") is not None else "")
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)
    return out


def nfkc_clean(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    if s.isascii():
        if "  " not in s and "\t" not in s and "\n" not in s and "\r" not in s and "\x0b" not in s and "\x0c" not in s:
            return s.strip()
        return " ".join(s.split())
    s = unicodedata.normalize("NFKC", s)
    return " ".join(s.split())


_DIM_MULT_RE = re.compile(r"(?<=[\d\u4e00-\u9fffa-zA-Z])\s*[xX×*＊]\s*(?=\d)")


def normalize_loose(text: str) -> str:
    """NFKC + casefold + normalize dimension multipliers + strip whitespace/punctuation."""
    s = str(text or "")
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    s = s.casefold()
    s = _DIM_MULT_RE.sub("*", s)
    return _NON_ALNUM_CJK_RE.sub("", s)


def normalize_punct_space(text: str) -> str:
    """NFKC + casefold + normalize axis multipliers, punctuation spacing, and whitespace."""
    s = str(text or "")
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    s = s.casefold()
    s = _DIM_MULT_RE.sub("*", s)
    s = s.replace("×", "*").replace("＊", "*").replace("：", ":").replace("，", ",").replace("；", ";")
    s = _SPACE_RE.sub(" ", s).strip()
    return s


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def has_latin(text: str) -> bool:
    return bool(_LATIN_RE.search(text or ""))


def cjk_len(text: str) -> int:
    return len(_CJK_RE.findall(text or ""))


def is_unknown_value(
    val: Any,
    *,
    unknown_sentinels: frozenset[str],
    default_negative_sentinels: frozenset[str],
    attr_parse_cfg: dict[str, Any] | None = None,
    compiled_parse: CompiledAttrParse | None = None,
) -> bool:
    """Check whether `val` is empty/unknown while respecting per-attribute allowNegativeValues."""
    if val is None:
        return True
    if isinstance(val, (list, dict)):
        return len(val) == 0
    s = nfkc_clean(val)
    if not s:
        return True
    key = normalize_alias_key(s)
    if compiled_parse is not None:
        if key in compiled_parse.allow_negative_values:
            return False
        if key in unknown_sentinels or key in default_negative_sentinels:
            return True
        return key in compiled_parse.extra_unknown_sentinels
    cfg = attr_parse_cfg or {}
    allowed_neg = {normalize_alias_key(str(x)) for x in (cfg.get("allowNegativeValues") or []) if str(x).strip()}
    if key in allowed_neg:
        return False
    if key in unknown_sentinels:
        return True
    if key in default_negative_sentinels:
        return True
    extra_unk = {normalize_alias_key(str(x)) for x in (cfg.get("extraUnknownSentinels") or []) if str(x).strip()}
    return key in extra_unk


def is_explicit_other(val: Any, explicit_other_tokens: frozenset[str]) -> bool:
    s = nfkc_clean(val)
    if not s:
        return False
    return normalize_alias_key(s) in explicit_other_tokens


def _span_in_single_text(
    span: str,
    field_text: str,
    *,
    fold_fn: Any = None,
) -> bool:
    """Tolerant substring verification inside ONE field (whitespace/full-halfwidth/punct/trad-simp tolerant)."""
    if not span or not field_text:
        return False
    clean_span = nfkc_clean(span)
    clean_field = nfkc_clean(field_text)
    if fold_fn is not None:
        clean_span = fold_fn(clean_span)
        clean_field = fold_fn(clean_field)
    if clean_span in clean_field:
        return True
    if normalize_punct_space(clean_span) in normalize_punct_space(clean_field):
        return True
    loose_span = normalize_loose(clean_span)
    loose_field = normalize_loose(clean_field)
    if loose_span and loose_span in loose_field:
        return True
    # Allow multi-segment spans (e.g. comma/slash separated inside the same field) when every token appears in that field
    parts = [p for p in _SPAN_MULTI_SPLIT_RE.split(clean_span) if len(normalize_loose(p)) >= 1]
    if len(parts) >= 2:
        meaningful = [normalize_loose(p) for p in parts if normalize_loose(p)]
        if meaningful and all(tok in loose_field for tok in meaningful):
            return True
    return False


def verify_span_in_fields(
    span: str,
    source_field: str,
    field_texts: dict[str, str],
    *,
    allow_fallback: bool = True,
    fold_fn: Any = None,
) -> tuple[bool, str | None, bool, str]:
    """Verify verbatim span with NFKC/whitespace/punctuation tolerance and single-field fallback.

    Never accepts spans stitched across two different fields.
    Returns `(grounded, matched_field, fallback_used, reason)`.
    """
    clean_span = nfkc_clean(span)
    if not clean_span or not normalize_loose(clean_span):
        return False, None, False, "empty_span"

    src_key = nfkc_clean(source_field).strip("[] ")
    # 1. Direct match on declared source_field
    if src_key and src_key in field_texts:
        if _span_in_single_text(clean_span, field_texts[src_key], fold_fn=fold_fn):
            return True, src_key, False, "direct_field_match"

    # 2. Parent/prefix field match (e.g. model wrote "properties_map" while flattened key is "properties_map.X")
    if src_key:
        prefix = f"{src_key}."
        for fk, ftxt in field_texts.items():
            if fk.startswith(prefix) and _span_in_single_text(clean_span, ftxt, fold_fn=fold_fn):
                return True, fk, False, "nested_field_match"
        # Also tolerate case/whitespace mismatch in field name
        norm_src = normalize_loose(src_key)
        for fk, ftxt in field_texts.items():
            if normalize_loose(fk) == norm_src and _span_in_single_text(clean_span, ftxt, fold_fn=fold_fn):
                return True, fk, False, "normalized_field_name_match"

    # 3. Same-record whitelisted field fallback (strictly within ONE field)
    if allow_fallback:
        for fk, ftxt in field_texts.items():
            if _span_in_single_text(clean_span, ftxt, fold_fn=fold_fn):
                return True, fk, True, "fallback_field_match"

    return False, None, False, "span_not_found_in_record"


def _to_decimal(num_str: str) -> Decimal | None:
    clean = str(num_str or "").replace(",", "").strip()
    if not clean:
        return None
    try:
        d = Decimal(clean)
        if not d.is_finite():
            return None
        return d
    except InvalidOperation:
        return None


def _format_decimal(d: Decimal, max_decimals: int | None = None) -> str:
    if max_decimals is not None:
        q = Decimal("1") if int(max_decimals) <= 0 else Decimal("1." + "0" * int(max_decimals))
        d = d.quantize(q, rounding=ROUND_HALF_UP)
    norm = d.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _resolve_unit(
    raw_unit: str,
    *,
    unit_conversions: Any,
    preserve_units: Any,
    target_unit: str,
    preserve_units_sorted: tuple[tuple[str, str], ...] | None = None,
    unit_conversions_sorted: tuple[tuple[str, Decimal], ...] | None = None,
) -> tuple[str | None, Decimal | None, str]:
    """Resolve `(resolved_unit, factor, source_unit)` or `(None, None, raw_unit)` if unknown."""
    s_raw = str(raw_unit or "")
    u_clean = s_raw.strip() if s_raw.isascii() else unicodedata.normalize("NFKC", s_raw).strip()
    u_key = u_clean.casefold()
    if not u_key:
        return None, None, ""
    # Preserve-units check (exact or longest prefix)
    if preserve_units_sorted is not None:
        for pu, pu_low in preserve_units_sorted:
            if u_key == pu_low or u_key.startswith(pu_low):
                return pu, Decimal("1"), pu
    else:
        for pu in sorted(preserve_units, key=lambda s: (-len(s), s)):
            pu_low = pu.casefold()
            if u_key == pu_low or u_key.startswith(pu_low):
                return pu, Decimal("1"), pu
    if u_key in unit_conversions:
        return target_unit or u_clean, unit_conversions[u_key], u_clean
    if target_unit and u_key == target_unit.casefold():
        return target_unit, Decimal("1"), u_clean
    # Prefix match for trailing non-unit qualifier words (longest unit first)
    if unit_conversions_sorted is not None:
        for cand, fac in unit_conversions_sorted:
            if cand and u_key.startswith(cand):
                return target_unit or cand, fac, cand
    else:
        for cand in sorted(unit_conversions.keys(), key=lambda s: (-len(s), s)):
            if cand and u_key.startswith(cand):
                return target_unit or cand, unit_conversions[cand], cand
    return None, None, u_clean


def _normalize_mixed_fractions(text: str) -> str:
    """Convert common imperial mixed fractions (e.g. '9 1/4') to exact decimals ('9.25')."""
    def _repl(m: re.Match[str]) -> str:
        whole = int(m.group(1))
        num = int(m.group(2))
        den = int(m.group(3))
        if den in (2, 4, 8, 16) and 0 < num < den:
            val = Decimal(whole) + (Decimal(num) / Decimal(den))
            return _format_decimal(val)
        return m.group(0)

    return _MIXED_FRAC_RE.sub(_repl, text)


def _collect_declared_units(parse_cfg: dict[str, Any]) -> tuple[dict[str, Decimal], set[str], str, list[str]]:
    target_unit = str(parse_cfg.get("targetUnit") or "").strip()
    raw_conv = parse_cfg.get("unitConversions") or {}
    unit_conversions: dict[str, Decimal] = {}
    for k, v in raw_conv.items():
        dv = _to_decimal(str(v))
        if dv is not None:
            unit_conversions[unicodedata.normalize("NFKC", str(k)).strip().casefold()] = dv
    preserve_units = {
        unicodedata.normalize("NFKC", str(u)).strip()
        for u in (parse_cfg.get("preserveUnits") or [])
        if str(u).strip()
    }
    all_units = sorted(
        {
            *[unicodedata.normalize("NFKC", str(k)).strip() for k in raw_conv.keys() if str(k).strip()],
            *preserve_units,
            *([unicodedata.normalize("NFKC", target_unit).strip()] if target_unit else []),
        },
        key=lambda s: (-len(s), s),
    )
    return unit_conversions, preserve_units, target_unit, all_units


def _build_known_unit_pattern(all_units: list[str]) -> str:
    parts: list[str] = []
    for u in all_units:
        if not u:
            continue
        esc = re.escape(u)
        if u.isascii() and u[-1].isalpha():
            parts.append(rf"{esc}(?![A-Za-z])")
        else:
            parts.append(esc)
    return "|".join(parts)


def text_has_declared_unit(
    text: str,
    parse_cfg: dict[str, Any],
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> bool:
    """Return True if `text` contains a numeric measurement paired with a declared unit from `parse_cfg`."""
    s = _normalize_mixed_fractions(nfkc_clean(text))
    if not s:
        return False
    if compiled_parse is not None and compiled_parse.unit_spec is not None:
        rx = compiled_parse.unit_spec.has_declared_unit_re
        return rx is not None and rx.search(s) is not None
    _, _, _, all_units = _collect_declared_units(parse_cfg)
    unit_pat = _build_known_unit_pattern(all_units)
    if not unit_pat:
        return False
    return re.search(rf"\d+(?:,\d{{3}})*(?:\.\d+)?\s*(?:{unit_pat})", s, flags=re.IGNORECASE) is not None


def parse_decimal_measure(
    raw_val: Any,
    parse_cfg: dict[str, Any],
    *,
    implied_unit: str = "",
    compiled_parse: CompiledAttrParse | None = None,
) -> dict[str, Any]:
    """Parse scalar or multi-axis numeric measurements using Decimal with strict unit provenance."""
    measure_kind = str(parse_cfg.get("measureKind") or "scalar").strip().lower()
    require_unit = bool(parse_cfg.get("requireUnit", True))
    max_decimals = parse_cfg.get("maxDecimals")
    axis_joiner = str(parse_cfg.get("axisJoiner") or "×")
    min_axes = int(parse_cfg.get("minAxes") or 1)
    max_axes = int(parse_cfg.get("maxAxes") or (1 if measure_kind == "scalar" else 3))

    uspec = compiled_parse.unit_spec if compiled_parse is not None else None
    if uspec is not None:
        min_val = uspec.min_val
        max_val = uspec.max_val
        unit_conversions: Any = uspec.unit_conversions
        preserve_units: Any = ()
        preserve_units_sorted = uspec.preserve_units_sorted
        unit_conversions_sorted = uspec.unit_conversions_sorted
        target_unit = uspec.target_unit
        unit_pat = uspec.unit_pat
        known_unit_re = uspec.known_unit_re
        trailing_unit_re = uspec.trailing_unit_re
    else:
        min_val = _to_decimal(str(parse_cfg["minValue"])) if parse_cfg.get("minValue") is not None else None
        max_val = _to_decimal(str(parse_cfg["maxValue"])) if parse_cfg.get("maxValue") is not None else None
        unit_conversions, preserve_units, target_unit, all_units = _collect_declared_units(parse_cfg)
        preserve_units_sorted = None
        unit_conversions_sorted = None
        unit_pat = _build_known_unit_pattern(all_units)
        known_unit_re = re.compile(rf"(\d+(?:,\d{{3}})*(?:\.\d+)?)\s*({unit_pat})", flags=re.IGNORECASE) if unit_pat else None
        trailing_unit_re = re.compile(rf"({unit_pat})\s*$", flags=re.IGNORECASE) if unit_pat else None

    s = _normalize_mixed_fractions(nfkc_clean(raw_val))
    if not s:
        return {"status": "missing", "value": None, "parsedValue": None, "warning": "empty_measure"}

    # R3.1: slash double-value numeric range (e.g. "10/12 x 20 u") cannot be uniquely determined -> unverifiable
    if bool(parse_cfg.get("rejectSlashRangeAsUnverifiable", True)) and _SLASH_RANGE_NUM_RE.search(s):
        return {
            "status": "unverifiable",
            "unverifiableLabel": str(parse_cfg.get("unverifiableLabel") or "无法判定"),
            "value": None,
            "parsedValue": None,
            "warning": "slash_range_unverifiable",
        }

    raw_axes: list[tuple[Decimal, str, str]] = []  # (num, unit_str, axis_name)

    if measure_kind == "multi_axis":
        preserve_source_axis_order = bool(parse_cfg.get("preserveSourceAxisOrder", False))
        if uspec is not None:
            axis_order: Any = uspec.axis_order
            axis_exclude_prefixes: Any = uspec.axis_exclude_prefixes
        else:
            axis_order = [str(a) for a in (parse_cfg.get("axisOrder") or [])]
            axis_exclude_prefixes = [str(p).strip() for p in (parse_cfg.get("axisExcludePrefixes") or []) if str(p).strip()]

        # Pre-count unlabeled separated numeric chunks to prevent partial-label runs from silently dropping axes
        sep_tokens = [t.strip() for t in _AXIS_SEP_RE.split(s) if t.strip()]
        sep_num_count = sum(1 for tok in sep_tokens if _NUM_UNIT_RE.search(tok))

        # 1. Try labeled axes extraction first using strict declared unit alternation (never swallows adjacent labels/x)
        labeled_hits: dict[str, tuple[Decimal, str]] = {}
        ordered_labeled_hits: list[tuple[Decimal, str, str]] = []
        has_axis_labels = (
            bool(uspec.axis_label_specs)
            if uspec is not None
            else bool(axis_order and isinstance(parse_cfg.get("axisLabels"), dict) and parse_cfg.get("axisLabels"))
        )
        if has_axis_labels:
            trailing_u = ""
            if trailing_unit_re is not None:
                m_end = trailing_unit_re.search(s)
                if m_end:
                    trailing_u = m_end.group(1).strip()

            all_label_matches: list[tuple[str, str, int, int, Decimal, str]] = []
            if uspec is not None:
                for axis_key, cjk_re, asc_re in uspec.axis_label_specs:
                    if cjk_re is not None:
                        for m in cjk_re.finditer(s):
                            if axis_exclude_prefixes:
                                before = s[: m.start(1)].rstrip()
                                if any(before.endswith(pref) for pref in axis_exclude_prefixes):
                                    continue
                            dv = _to_decimal(m.group(2))
                            if dv is None:
                                continue
                            u_tok = (m.group(3) or "").strip()
                            u_final = u_tok or trailing_u
                            all_label_matches.append((axis_key, m.group(1).strip(), m.start(1), m.end(2), dv, u_final))
                    if asc_re is not None:
                        for m in asc_re.finditer(s):
                            dv = _to_decimal(m.group(2))
                            if dv is None:
                                continue
                            u_tok = (m.group(3) or "").strip()
                            u_final = u_tok or trailing_u
                            all_label_matches.append((axis_key, m.group(1).strip(), m.start(1), m.end(2), dv, u_final))
            else:
                axis_labels = parse_cfg.get("axisLabels") or {}
                unit_grp = rf"(?:\s*({unit_pat}))?" if unit_pat else r"()"
                for axis_key in axis_order:
                    labels = [str(x).strip() for x in (axis_labels.get(axis_key) or []) if str(x).strip()]
                    if not labels:
                        continue
                    cjk_labels = [lb for lb in labels if has_cjk(lb)]
                    ascii_labels = [lb for lb in labels if not has_cjk(lb)]

                    if cjk_labels:
                        cjk_pat = "|".join(re.escape(lb) for lb in sorted(cjk_labels, key=len, reverse=True))
                        for m in re.finditer(
                            rf"({cjk_pat})\s*[:：=]?\s*(\d+(?:,\d{{3}})*(?:\.\d+)?){unit_grp}",
                            s,
                            flags=re.IGNORECASE,
                        ):
                            if axis_exclude_prefixes:
                                before = s[: m.start(1)].rstrip()
                                if any(before.endswith(pref) for pref in axis_exclude_prefixes):
                                    continue
                            dv = _to_decimal(m.group(2))
                            if dv is None:
                                continue
                            u_tok = (m.group(3) or "").strip()
                            u_final = u_tok or trailing_u
                            all_label_matches.append((axis_key, m.group(1).strip(), m.start(1), m.end(2), dv, u_final))

                    if ascii_labels:
                        asc_pat = "|".join(re.escape(lb) for lb in sorted(ascii_labels, key=len, reverse=True))
                        for m in re.finditer(
                            rf"(?:^|[\s×xX*＊,，、;/])({asc_pat})(?![A-Za-z])\s*[:：=]?\s*(\d+(?:,\d{{3}})*(?:\.\d+)?){unit_grp}",
                            s,
                            flags=re.IGNORECASE,
                        ):
                            dv = _to_decimal(m.group(2))
                            if dv is None:
                                continue
                            u_tok = (m.group(3) or "").strip()
                            u_final = u_tok or trailing_u
                            all_label_matches.append((axis_key, m.group(1).strip(), m.start(1), m.end(2), dv, u_final))

            # Deduplicate overlapping matches (longest label wins at same num span), preserve left-to-right order
            all_label_matches.sort(key=lambda x: (x[2], -(x[3] - x[2]), -len(x[1])))
            occupied_end = -1
            overflow_matches: list[tuple[str, str, int, Decimal, str]] = []
            for axis_key, lbl_str, pos_start, pos_end, dv, u_final in all_label_matches:
                if pos_start < occupied_end:
                    continue
                occupied_end = pos_end
                if len(ordered_labeled_hits) < max_axes:
                    ordered_labeled_hits.append((dv, u_final, axis_key))
                if axis_key not in labeled_hits:
                    labeled_hits[axis_key] = (dv, u_final)
                else:
                    overflow_matches.append((axis_key, lbl_str, pos_start, dv, u_final))

            if not preserve_source_axis_order and overflow_matches:
                empty_axes = [ak for ak in axis_order if ak not in labeled_hits]
                for idx_ov, (orig_ak, _lbl_str, _pos, dv, u_final) in enumerate(overflow_matches):
                    if idx_ov < len(empty_axes):
                        target_empty = empty_axes[idx_ov]
                        if axis_order.index(target_empty) < axis_order.index(orig_ak):
                            labeled_hits[target_empty] = labeled_hits[orig_ak]
                            labeled_hits[orig_ak] = (dv, u_final)
                        else:
                            labeled_hits[target_empty] = (dv, u_final)

            # Only accept labeled hits if they didn't silently lose axes from a partially-labeled multi-axis string
            if preserve_source_axis_order:
                if ordered_labeled_hits and not (2 <= sep_num_count <= max_axes and len(ordered_labeled_hits) < sep_num_count):
                    raw_axes.extend(ordered_labeled_hits)
            elif labeled_hits and not (2 <= sep_num_count <= max_axes and len(labeled_hits) < sep_num_count):
                for ak in axis_order:
                    if ak in labeled_hits:
                        dv, u_str = labeled_hits[ak]
                        raw_axes.append((dv, u_str, ak))

        # 2. Fallback: unlabeled separated axes (e.g. "30.00 u x 40.50 u", "10.5x22x7.5u", "40u")
        if not raw_axes:
            parsed_toks: list[tuple[Decimal, str]] = []
            for tok in sep_tokens:
                m_known = known_unit_re.search(tok) if known_unit_re is not None else None
                if m_known:
                    dv = _to_decimal(m_known.group(1))
                    if dv is not None:
                        parsed_toks.append((dv, m_known.group(2).strip()))
                        continue
                m = _NUM_UNIT_RE.search(tok)
                if not m:
                    continue
                dv = _to_decimal(m.group("num"))
                if dv is None:
                    continue
                parsed_toks.append((dv, (m.group("unit") or "").strip()))
            if parsed_toks:
                if bool(parse_cfg.get("takeLeadingAxesWhenTriple")) and len(parsed_toks) == max_axes + 1:
                    trailing_shared = parsed_toks[-1][1]
                    parsed_toks = parsed_toks[:max_axes]
                    if trailing_shared and not parsed_toks[-1][1]:
                        parsed_toks[-1] = (parsed_toks[-1][0], trailing_shared)
                shared_u = ""
                for _, u_cand in reversed(parsed_toks):
                    if u_cand:
                        ru, _, _ = _resolve_unit(
                            u_cand,
                            unit_conversions=unit_conversions,
                            preserve_units=preserve_units,
                            target_unit=target_unit,
                            preserve_units_sorted=preserve_units_sorted,
                            unit_conversions_sorted=unit_conversions_sorted,
                        )
                        if ru is not None:
                            shared_u = u_cand
                            break
                for idx, (dv, u_cand) in enumerate(parsed_toks):
                    ak = axis_order[idx] if idx < len(axis_order) else f"axis_{idx}"
                    raw_axes.append((dv, u_cand or shared_u, ak))
    else:
        # Scalar measurement (prefer declared unit match first so trailing non-unit text never breaks resolution)
        m_known = known_unit_re.search(s) if known_unit_re is not None else None
        if m_known:
            dv = _to_decimal(m_known.group(1))
            if dv is not None:
                raw_axes.append((dv, m_known.group(2).strip(), "value"))
        else:
            m = _NUM_UNIT_RE.search(s)
            if m:
                dv = _to_decimal(m.group("num"))
                if dv is not None:
                    raw_axes.append((dv, (m.group("unit") or "").strip(), "value"))

    if not raw_axes or len(raw_axes) < min_axes or len(raw_axes) > max_axes:
        return {
            "status": "missing",
            "value": None,
            "parsedValue": None,
            "warning": f"measure_axis_count_invalid({len(raw_axes)})",
        }

    converted_axes: list[str] = []
    source_axes: list[str] = []
    axis_names: list[str] = []
    resolved_units: list[str] = []
    source_units: list[str] = []
    factors: list[str] = []

    for dv, u_str, ak in raw_axes:
        effective_u = u_str or implied_unit
        if not effective_u:
            if require_unit:
                return {
                    "status": "missing",
                    "value": None,
                    "parsedValue": None,
                    "warning": "missing_explicit_unit",
                }
            res_u = target_unit
            factor = Decimal("1")
            src_u = ""
        else:
            res_u, factor, src_u = _resolve_unit(
                effective_u,
                unit_conversions=unit_conversions,
                preserve_units=preserve_units,
                target_unit=target_unit,
                preserve_units_sorted=preserve_units_sorted,
                unit_conversions_sorted=unit_conversions_sorted,
            )
            if res_u is None or factor is None:
                return {
                    "status": "missing",
                    "value": None,
                    "parsedValue": None,
                    "warning": f"unknown_unit({effective_u})",
                }
        conv = dv * factor
        if min_val is not None and conv < min_val:
            return {
                "status": "missing",
                "value": None,
                "parsedValue": None,
                "warning": f"value_below_min({conv}<{min_val})",
            }
        if max_val is not None and conv > max_val:
            return {
                "status": "missing",
                "value": None,
                "parsedValue": None,
                "warning": f"value_above_max({conv}>{max_val})",
            }
        converted_axes.append(_format_decimal(conv, max_decimals))
        source_axes.append(_format_decimal(dv))
        axis_names.append(ak)
        resolved_units.append(res_u)
        source_units.append(src_u or effective_u)
        factors.append(_format_decimal(factor))

    # All axes must share one resolved unit after conversion
    if len(set(resolved_units)) != 1:
        return {
            "status": "missing",
            "value": None,
            "parsedValue": None,
            "warning": f"mixed_resolved_units({resolved_units})",
        }
    final_unit = resolved_units[0]
    display_val = f"{axis_joiner.join(converted_axes)}{final_unit}"
    return {
        "status": "ok",
        "value": display_val,
        "parsedValue": {
            "axes": converted_axes,
            "axisNames": axis_names,
            "unit": final_unit,
            "sourceAxes": source_axes,
            "sourceUnits": source_units,
            "conversionFactors": factors,
            "impliedUnitUsed": bool(implied_unit and not any(u for _, u, _ in raw_axes)),
        },
        "warning": None,
    }


def parse_composite_axis_columns(
    raw_item: dict[str, Any],
    axis_contract: dict[str, Any],
    parse_cfg: dict[str, Any],
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> dict[str, Any] | None:
    """Build a multi-axis measure strictly from unit-contracted structured columns."""
    fields = [str(f) for f in (axis_contract.get("fields") or []) if str(f)]
    implied_unit = str(axis_contract.get("impliedUnit") or "").strip()
    if not fields or not implied_unit:
        return None
    min_axis = _to_decimal(str(axis_contract["minAxisValue"])) if axis_contract.get("minAxisValue") is not None else Decimal("0")
    max_axis = _to_decimal(str(axis_contract["maxAxisValue"])) if axis_contract.get("maxAxisValue") is not None else None
    require_all = bool(axis_contract.get("requirePositiveAll", True))

    vals: list[Decimal] = []
    used_fields: list[str] = []
    for fk in fields:
        raw_v = raw_item.get(fk)
        if raw_v is None or str(raw_v).strip() == "":
            if require_all:
                return None
            continue
        dv = _to_decimal(str(raw_v))
        if dv is None or dv <= Decimal("0"):
            if require_all:
                return None
            continue
        if min_axis is not None and dv < min_axis:
            return None
        if max_axis is not None and dv > max_axis:
            return None
        vals.append(dv)
        used_fields.append(fk)

    if not vals:
        return None
    joiner = str(parse_cfg.get("axisJoiner") or "×")
    raw_expr = joiner.join(_format_decimal(v) for v in vals)
    parsed = parse_decimal_measure(raw_expr, parse_cfg, implied_unit=implied_unit, compiled_parse=compiled_parse)
    if parsed.get("status") != "ok":
        return None
    parsed["sourceFields"] = used_fields
    parsed["rawSpan"] = raw_expr
    return parsed


def parse_pattern_value(
    raw_val: Any,
    parse_cfg: dict[str, Any],
    *,
    span: str = "",
    source_field: str = "",
    from_structured: bool = False,
    compiled_parse: CompiledAttrParse | None = None,
) -> dict[str, Any]:
    """Validate structured pattern attributes (e.g., codes/seasons/sizes) purely from config regexes."""
    s = nfkc_clean(raw_val)
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_pattern"}
    s = s.strip(_QUOTE_CHARS + " ")

    # R3.1: declarative unverifiable patterns (e.g. slash dual-year "2021/2022" or dual-season "SS21/FW21")
    if compiled_parse is not None:
        for urx in compiled_parse.unverifiable_patterns:
            if urx.search(s):
                return {
                    "status": "unverifiable",
                    "unverifiableLabel": str(parse_cfg.get("unverifiableLabel") or "无法判定"),
                    "value": None,
                    "warning": f"unverifiable_pattern({s})",
                }
    else:
        for upat in parse_cfg.get("unverifiablePatterns") or []:
            if upat and re.search(str(upat), s, flags=re.IGNORECASE):
                return {
                    "status": "unverifiable",
                    "unverifiableLabel": str(parse_cfg.get("unverifiableLabel") or "无法判定"),
                    "value": None,
                    "warning": f"unverifiable_pattern({s})",
                }

    # Optional: if raw_val is a bare number while `span` carries that same number with a declared unit suffix,
    # restore the unit from `span` so unitful sizes/measurements never drop their unit.
    if span and parse_cfg.get("preserveSpanUnit") and _STRICT_NUM_RE.fullmatch(s):
        u_alt = compiled_parse.span_unit_suffix_alt if compiled_parse is not None else ""
        if not u_alt and compiled_parse is None:
            unit_suffixes = [str(u).strip() for u in (parse_cfg.get("spanUnitSuffixes") or []) if str(u).strip()]
            if unit_suffixes:
                u_alt = "|".join(re.escape(u) for u in sorted(unit_suffixes, key=len, reverse=True))
        if u_alt:
            m_su = re.search(rf"(?<!\d){re.escape(s)}\s*({u_alt})(?![A-Za-z])", nfkc_clean(span), flags=re.IGNORECASE)
            if m_su:
                s = f"{s}{m_su.group(1)}"

    # Declarative valueMap before uppercase/pattern checks
    if compiled_parse is not None:
        if compiled_parse.value_map_norm:
            hit = compiled_parse.value_map_norm.get(normalize_alias_key(s))
            if hit is not None:
                s = hit
    else:
        val_map = parse_cfg.get("valueMap") or {}
        if isinstance(val_map, dict) and val_map:
            norm_map = {normalize_alias_key(str(k)): str(v) for k, v in val_map.items() if str(k).strip()}
            hit = norm_map.get(normalize_alias_key(s))
            if hit is not None:
                s = hit

    if parse_cfg.get("uppercase"):
        # Uppercase ASCII letters while keeping non-ASCII exact (preserve lowercase unit suffixes like cm/mm/in)
        m_low_u = None
        if compiled_parse is not None:
            if compiled_parse.preserve_lower_unit_re is not None:
                m_low_u = compiled_parse.preserve_lower_unit_re.fullmatch(s)
        else:
            preserve_lower = [str(u).strip().lower() for u in (parse_cfg.get("preserveLowercaseUnits") or []) if str(u).strip()]
            if preserve_lower:
                u_alt_l = "|".join(re.escape(u) for u in sorted(preserve_lower, key=len, reverse=True))
                m_low_u = re.fullmatch(rf"(.+?)\s*({u_alt_l})", s, flags=re.IGNORECASE)
        if m_low_u:
            head = "".join(ch.upper() if ("a" <= ch <= "z") else ch for ch in m_low_u.group(1).strip())
            s = f"{head}{m_low_u.group(2).lower()}"
        else:
            s = "".join(ch.upper() if ("a" <= ch <= "z") else ch for ch in s)

    s_nk = normalize_alias_key(s)
    if compiled_parse is not None:
        if compiled_parse.reject_exact_values and s_nk in compiled_parse.reject_exact_values:
            return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
        for rrx in compiled_parse.reject_patterns:
            if rrx.search(s):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
        if compiled_parse.value_context_gates:
            cgate = compiled_parse.value_context_gates.get(s_nk)
            if cgate is not None:
                span_txt = nfkc_clean(span or str(raw_val))
                field_txt = nfkc_clean(source_field)
                ok_span = any(rx.search(span_txt) for rx in cgate.patterns) if cgate.patterns else False
                ok_field = (
                    bool(field_txt) and any(rx.search(field_txt) for rx in cgate.field_patterns)
                    if cgate.field_patterns
                    else False
                )
                if not (ok_span or ok_field):
                    return {"status": "missing", "value": None, "warning": f"missing_required_value_context({s})"}
        if compiled_parse.valid_patterns:
            compact = _SPACE_RE.sub("", s)
            matched = False
            for vrx in compiled_parse.valid_patterns:
                if vrx.fullmatch(s) or vrx.fullmatch(compact):
                    matched = True
                    if vrx.fullmatch(compact):
                        s = compact
                    break
            if not matched:
                return {"status": "missing", "value": None, "warning": f"pattern_mismatch({s})"}
        return {"status": "ok", "value": s, "parsedValue": {"pattern": s}, "warning": None}

    reject_exact = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    if s_nk in reject_exact:
        return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
    for rpat in parse_cfg.get("rejectPatterns") or []:
        if re.search(str(rpat), s, flags=re.IGNORECASE):
            return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}

    # Optional per-value context gate (e.g. single-letter sentinel only accepted when explicit cue or dedicated size field backs it)
    ctx_gates = parse_cfg.get("valueRequireSpanContext") or {}
    if isinstance(ctx_gates, dict) and ctx_gates:
        gate = None
        for gk, gspec in ctx_gates.items():
            if normalize_alias_key(str(gk)) == s_nk and isinstance(gspec, dict):
                gate = gspec
                break
        if gate is not None:
            span_txt = nfkc_clean(span or str(raw_val))
            field_txt = nfkc_clean(source_field)
            pats = [str(p) for p in (gate.get("patterns") or []) if str(p).strip()]
            field_pats = [str(p) for p in (gate.get("orFieldNamePatterns") or []) if str(p).strip()]
            ok_span = any(re.search(p, span_txt, flags=re.IGNORECASE) for p in pats) if pats else False
            ok_field = (
                bool(field_txt) and any(re.search(fp, field_txt, flags=re.IGNORECASE) for fp in field_pats)
                if field_pats
                else False
            )
            if not (ok_span or ok_field):
                return {"status": "missing", "value": None, "warning": f"missing_required_value_context({s})"}

    valid_pats = [str(p) for p in (parse_cfg.get("validPatterns") or []) if str(p).strip()]
    if valid_pats:
        compact = _SPACE_RE.sub("", s)
        matched = False
        for vp in valid_pats:
            if re.fullmatch(vp, s, flags=re.IGNORECASE) or re.fullmatch(vp, compact, flags=re.IGNORECASE):
                matched = True
                if re.fullmatch(vp, compact, flags=re.IGNORECASE):
                    s = compact
                break
        if not matched:
            return {"status": "missing", "value": None, "warning": f"pattern_mismatch({s})"}
    return {"status": "ok", "value": s, "parsedValue": {"pattern": s}, "warning": None}


def parse_identifier_value(
    raw_val: Any,
    parse_cfg: dict[str, Any],
    *,
    from_structured: bool = False,
    compiled_parse: CompiledAttrParse | None = None,
) -> dict[str, Any]:
    """Deterministic identifier cleaner preserving case contract, leading zeros, and hyphens."""
    raw_str = "" if raw_val is None else str(raw_val)
    if compiled_parse is not None:
        if compiled_parse.pre_replace_regexes and raw_str:
            raw_str = apply_pre_normalize_patterns(raw_str, None, compiled_pairs=compiled_parse.pre_replace_regexes)
    elif parse_cfg.get("preReplaceRegexes") and raw_str:
        raw_str = apply_pre_normalize_patterns(raw_str, parse_cfg.get("preReplaceRegexes"))
    s = nfkc_clean(raw_str)
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_identifier"}
    if compiled_parse is not None:
        if compiled_parse.replace_regexes:
            s = apply_pre_normalize_patterns(s, None, compiled_pairs=compiled_parse.replace_regexes).strip()
            if not s:
                return {"status": "missing", "value": None, "warning": "empty_after_replace"}
    elif parse_cfg.get("replaceRegexes"):
        s = apply_pre_normalize_patterns(s, parse_cfg.get("replaceRegexes")).strip()
        if not s:
            return {"status": "missing", "value": None, "warning": "empty_after_replace"}
    s = _TRAILING_BALANCED_PAREN_RE.sub("", s).strip()
    s = _TRAILING_OPEN_PAREN_RE.sub("", s).strip()

    # Optional: strip trailing CJK noun suffixes (e.g. generic part word appended to code)
    cjk_sfxs = (
        compiled_parse.strip_trailing_cjk_suffixes
        if compiled_parse is not None
        else sorted([str(x).strip() for x in (parse_cfg.get("stripTrailingCjkSuffixes") or []) if str(x).strip()], key=len, reverse=True)
    )
    for tsfx in cjk_sfxs:
        if s.endswith(tsfx):
            s = s[: -len(tsfx)].strip()

    # Optional: strip leading CJK prefix (e.g. brand/color word prepended to alphanumeric code)
    if parse_cfg.get("stripLeadingCjkPrefix") and has_cjk(s):
        stripped = _LEADING_CJK_CODE_PREFIX_RE.sub("", s).strip()
        if stripped:
            s = stripped

    # Check rejectPatterns BEFORE optional trailing CJK strip so unitful measurements are rejected intact
    if compiled_parse is not None:
        for rrx in compiled_parse.reject_patterns:
            if rrx.search(s):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
    else:
        for rpat in parse_cfg.get("rejectPatterns") or []:
            if re.search(str(rpat), s, flags=re.IGNORECASE):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}

    # Optional: strip trailing CJK descriptors glued after code (skip if matching declared exclude/unit patterns)
    if parse_cfg.get("stripTrailingCjkAfterCode") and has_cjk(s):
        if compiled_parse is not None:
            excl_hit = any(erx.search(s) for erx in compiled_parse.strip_trailing_cjk_exclude_patterns)
        else:
            excl_pats = [str(p) for p in (parse_cfg.get("stripTrailingCjkExcludePatterns") or []) if str(p).strip()]
            excl_hit = any(re.search(ep, s, flags=re.IGNORECASE) for ep in excl_pats)
        if not excl_hit:
            stripped_tail = _TRAILING_CJK_AFTER_CODE_RE.sub("", s).strip()
            if stripped_tail:
                s = stripped_tail

    # Regex prefix patterns (e.g. Cal. / Cal / Calibre with boundary check)
    if compiled_parse is not None:
        for prx in compiled_parse.strip_prefix_patterns:
            rem = prx.sub("", s, count=1).strip()
            if rem:
                s = rem
        if compiled_parse.strip_prefixes:
            changed = True
            while changed:
                changed = False
                s_low = s.casefold()
                for pfx, pfx_low in compiled_parse.strip_prefixes:
                    if s_low.startswith(pfx_low):
                        rem = s[len(pfx):].lstrip(" :：.-_")
                        if rem:
                            s = rem
                            changed = True
                            break
    else:
        for ppat in parse_cfg.get("stripPrefixPatterns") or []:
            rem = re.sub(str(ppat), "", s, count=1, flags=re.IGNORECASE).strip()
            if rem:
                s = rem
        prefixes = [str(p).strip() for p in (parse_cfg.get("stripPrefixes") or []) if str(p).strip()]
        if prefixes:
            changed = True
            while changed:
                changed = False
                for pfx in sorted(prefixes, key=len, reverse=True):
                    if s.casefold().startswith(pfx.casefold()):
                        rem = s[len(pfx):].lstrip(" :：.-_")
                        if rem:
                            s = rem
                            changed = True
                            break
    s = s.strip(" ,，;；。()（）[]【】" + _QUOTE_CHARS)

    # Strip isolated trailing placeholder tokens (e.g. " F" appended by platform after real code)
    trailing_toks = (
        compiled_parse.strip_trailing_tokens
        if compiled_parse is not None
        else {str(t).strip().casefold() for t in (parse_cfg.get("stripTrailingTokens") or []) if str(t).strip()}
    )
    if trailing_toks:
        parts = s.split()
        while len(parts) >= 2 and parts[-1].casefold() in trailing_toks:
            parts.pop()
        s = " ".join(parts).strip()

    if not from_structured:
        ws_tokens = [tok for tok in s.split() if tok]
        if parse_cfg.get("rejectAlphaWordInTextCode"):
            # Reject named style/series phrases with numbers (e.g. "Style 25", "25Name", "Name30", "AB 25")
            for tok in ws_tokens:
                if len(tok) >= 2 and tok.isalpha() and any(ch.islower() for ch in tok):
                    return {"status": "missing", "value": None, "warning": "alpha_word_in_text_code_rejected"}
                if _TEXT_CODE_SHORT_NUM_ALPHA_RE.fullmatch(tok) or _TEXT_CODE_ALPHA_SHORT_NUM_RE.fullmatch(tok):
                    return {"status": "missing", "value": None, "warning": "style_plus_short_num_rejected"}
            if _TEXT_CODE_SHORT_UPPER_NUM_RE.fullmatch(s):
                return {"status": "missing", "value": None, "warning": "short_upper_plus_num_rejected"}
        elif parse_cfg.get("rejectMultiWordAlphaPhrase") or parse_cfg.get("rejectMultiWordLowercasePhrase"):
            if len(ws_tokens) >= 2:
                lower_alpha = sum(1 for tok in ws_tokens if tok.isalpha() and any(ch.islower() for ch in tok))
                if lower_alpha >= 2:
                    return {"status": "missing", "value": None, "warning": "multi_word_alpha_phrase_rejected"}

    if parse_cfg.get("stripSpaces", True):
        s = _SPACE_RE.sub("", s)
    else:
        s = _SPACE_RE.sub(" ", s).strip()
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_after_strip"}
    min_len = int(parse_cfg.get("minLen") or 2)
    max_len = int(parse_cfg.get("maxLen") or 64)
    if len(s) < min_len or len(s) > max_len:
        return {"status": "missing", "value": None, "warning": f"invalid_len({len(s)})"}
    if parse_cfg.get("rejectCjk", True) and has_cjk(s):
        return {"status": "missing", "value": None, "warning": "cjk_rejected"}
    reject_exact = (
        compiled_parse.reject_exact_values
        if compiled_parse is not None
        else {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    )
    if reject_exact and normalize_alias_key(s) in reject_exact:
        return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
    if compiled_parse is not None:
        allow_struct_alpha = bool(
            from_structured
            and compiled_parse.allow_struct_alpha_re is not None
            and compiled_parse.allow_struct_alpha_re.fullmatch(s)
        )
    else:
        alpha_min = int(parse_cfg.get("allowAlphaWhenStructuredMinLen") or 6)
        alpha_max = int(parse_cfg.get("allowAlphaWhenStructuredMaxLen") or 20)
        allow_struct_alpha = bool(
            from_structured
            and parse_cfg.get("allowAlphaWhenStructured")
            and re.fullmatch(rf"[A-Za-z]{{{alpha_min},{alpha_max}}}", s)
        )
    if parse_cfg.get("requireDigit", True) and not allow_struct_alpha and not _DIGIT_RE.search(s):
        return {"status": "missing", "value": None, "warning": "digit_required"}
    if parse_cfg.get("uppercase", True) and not has_cjk(s):
        s = s.upper()
    if compiled_parse is not None:
        for rrx in compiled_parse.reject_patterns:
            if rrx.search(s):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
        if not from_structured:
            for rrx in compiled_parse.reject_patterns_text_only:
                if rrx.search(s):
                    return {"status": "missing", "value": None, "warning": f"rejected_text_pattern({s})"}
    else:
        for rpat in parse_cfg.get("rejectPatterns") or []:
            if re.search(str(rpat), s, flags=re.IGNORECASE):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
        if not from_structured:
            for rpat in parse_cfg.get("rejectPatternsTextOnly") or []:
                if re.search(str(rpat), s, flags=re.IGNORECASE):
                    return {"status": "missing", "value": None, "warning": f"rejected_text_pattern({s})"}
    return {"status": "ok", "value": s, "parsedValue": {"code": s}, "warning": None}


def split_bilingual_prefer_cjk(val: str) -> str:
    """When an entity string has explicit bilingual apposition (`EN/CN` or `CN/EN`), return the CJK side."""
    s = nfkc_clean(val)
    if not (has_cjk(s) and has_latin(s)):
        return s
    parts = [p.strip(" -_·") for p in _BILINGUAL_SPLIT_RE.split(s) if p.strip(" -_·")]
    if len(parts) == 2:
        p0, p1 = parts[0], parts[1]
        if has_cjk(p0) and not has_latin(p0) and has_latin(p1) and not has_cjk(p1):
            return p0
        if has_cjk(p1) and not has_latin(p1) and has_latin(p0) and not has_cjk(p0):
            return p1
    return s


def apply_text_cleaners(
    raw_val: Any,
    parse_cfg: dict[str, Any],
    *,
    parent_values: list[str] | None = None,
    span: str = "",
    source_field: str = "",
    unknown_sentinels: frozenset[str] | None = None,
    protected_norms: frozenset[str] | None = None,
    extra_strip_suffixes: list[str] | tuple[str, ...] | None = None,
    fold_fn: Any = None,
    compiled_parse: CompiledAttrParse | None = None,
    use_lexicon_suffixes: bool = False,
    strip_latin_parent_prefix_override: bool | None = None,
) -> dict[str, Any]:
    """Apply declarative cleaners, markers, slash-segment policy, value maps, and suffix strippers."""
    s = nfkc_clean(raw_val)
    if fold_fn is not None and s:
        s = fold_fn(s)
    if compiled_parse is not None:
        if compiled_parse.pre_normalize_patterns and s:
            s = apply_pre_normalize_patterns(s, None, compiled_pairs=compiled_parse.pre_normalize_patterns).strip()
    elif parse_cfg.get("preNormalizePatterns") and s:
        s = apply_pre_normalize_patterns(s, parse_cfg.get("preNormalizePatterns")).strip()
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_text"}

    if parse_cfg.get("stripQuotes"):
        s = s.strip(_QUOTE_CHARS + " ").strip()

    # 1. Strip declared trailing deprecation/noise markers FIRST before any other check
    if compiled_parse is not None:
        marker_pairs = compiled_parse.strip_trailing_markers
    else:
        markers = [str(x).strip() for x in (parse_cfg.get("stripTrailingMarkers") or []) if str(x).strip()]
        marker_pairs = tuple((mk, mk.casefold()) for mk in sorted(markers, key=len, reverse=True))
    if marker_pairs:
        changed = True
        while changed:
            changed = False
            s_low = s.casefold()
            for mk, mk_low in marker_pairs:
                if s_low.endswith(mk_low):
                    cand = s[: -len(mk)].strip(" -_·/()（）" + _QUOTE_CHARS)
                    s = cand
                    changed = True
                    break
        if not s:
            return {"status": "missing", "value": None, "warning": "empty_after_marker_strip"}

    reject_exact_set = (
        compiled_parse.reject_exact_values
        if compiled_parse is not None
        else {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    )

    # 2. Optional slash-segment policy (e.g. "CategoryOrAlias/CoreName" -> "CoreName", preserving numeric ratios like "12/12")
    slash_policy = str(parse_cfg.get("slashSegmentPolicy") or "").strip().lower()
    prot_set = protected_norms or frozenset()
    if slash_policy == "last_non_rejected" and ("/" in s or "／" in s) and normalize_alias_key(s) not in prot_set:
        segs = [seg.strip() for seg in _SLASH_SPLIT_RE.split(s) if seg.strip()]
        if len(segs) >= 2 and not all(seg.isdigit() for seg in segs):
            unk_set = unknown_sentinels or frozenset()
            chosen_seg = None
            for seg in reversed(segs):
                nk = normalize_alias_key(seg)
                if nk and nk not in reject_exact_set and nk not in unk_set:
                    chosen_seg = seg
                    break
            if chosen_seg is None:
                return {"status": "missing", "value": None, "warning": f"all_slash_segments_rejected({s})"}
            s = chosen_seg

    if parse_cfg.get("preferBilingualChinese"):
        s = split_bilingual_prefer_cjk(s)

    # Check exact & regex rejects BEFORE suffix stripping so compound noise/style words
    # are rejected whole instead of leaving bogus leading fragments after suffix removal.
    s_nk = normalize_alias_key(s)
    if reject_exact_set and s_nk in reject_exact_set:
        return {"status": "missing", "value": None, "warning": f"rejected_exact_pre({s})"}
    if compiled_parse is not None:
        for rrx in compiled_parse.reject_patterns:
            if rrx.search(s):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern_pre({s})"}
    else:
        for rpat in parse_cfg.get("rejectPatterns") or []:
            if re.search(str(rpat), s, flags=re.IGNORECASE):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern_pre({s})"}

    # Strip configured suffixes iteratively (unless s is already a protected exact concept)
    suffix_by_last: Any = None
    if compiled_parse is not None and extra_strip_suffixes is None:
        if use_lexicon_suffixes:
            suffix_pairs = compiled_parse.strip_suffixes_with_lexicon
            suffix_by_last = compiled_parse.strip_suffixes_with_lexicon_by_last
        else:
            suffix_pairs = compiled_parse.strip_suffixes_base
            suffix_by_last = compiled_parse.strip_suffixes_base_by_last
    else:
        suffixes = [str(x).strip() for x in (parse_cfg.get("stripSuffixes") or []) if str(x).strip()]
        if extra_strip_suffixes:
            suffixes.extend(str(x).strip() for x in extra_strip_suffixes if str(x).strip())
        suffix_pairs = tuple((sfx, sfx.casefold()) for sfx in sorted(dict.fromkeys(suffixes), key=len, reverse=True))

    if suffix_pairs and s_nk not in prot_set:
        orig_cjk = cjk_len(s)
        changed = True
        while changed:
            changed = False
            if normalize_alias_key(s) in prot_set:
                break
            s_low = s.casefold()
            s_len = len(s)
            if not s_low:
                break
            cand_pairs = suffix_by_last.get(s_low[-1], ()) if suffix_by_last is not None else suffix_pairs
            for sfx, sfx_low in cand_pairs:
                if s_len > len(sfx) and s_low.endswith(sfx_low):
                    cand = s[: -len(sfx)].strip(" -_·/()（）" + _QUOTE_CHARS)
                    if not cand:
                        continue
                    if orig_cjk >= 2 and not has_latin(cand) and cjk_len(cand) < 2:
                        continue
                    if len(cand) < 1:
                        continue
                    s = cand
                    changed = True
                    break

    # R6.3: Strip parent attribute prefix (both CJK and Latin) with strict word-boundary & protection guards
    if parse_cfg.get("stripParentAttrPrefix") and parent_values and normalize_alias_key(s) not in prot_set:
        parent_clean = [
            fold_fn(nfkc_clean(p)) if fold_fn is not None else nfkc_clean(p)
            for p in parent_values
            if nfkc_clean(p)
        ]
        parent_norm_set = {normalize_alias_key(p) for p in parent_clean if p}
        protected_rem = (
            compiled_parse.parent_strip_protected_remainders
            if compiled_parse is not None
            else {
                normalize_alias_key(str(x))
                for x in (parse_cfg.get("parentStripProtectedRemainders") or [])
                if str(x).strip()
            }
        )
        allow_latin_strip = (
            bool(strip_latin_parent_prefix_override)
            if strip_latin_parent_prefix_override is not None
            else bool(parse_cfg.get("stripLatinParentPrefix", False))
        )
        candidates_p = [
            p for p in parent_clean
            if p and (has_cjk(p) or (allow_latin_strip and len(p) >= 2))
        ]
        s_low = s.casefold()
        for pfx in sorted(dict.fromkeys(candidates_p), key=len, reverse=True):
            if len(s) <= len(pfx) or not s_low.startswith(pfx.casefold()):
                continue
            rest = s[len(pfx):]
            if not rest:
                continue
            # Never split inside an ASCII word (e.g. prefix "Acme" must not split "Acmeland")
            last_p = pfx[-1]
            first_r = rest[0]
            if last_p.isascii() and last_p.isalnum() and first_r.isascii() and first_r.isalnum():
                continue
            rem = rest.lstrip(" -_·/()（）:：" + _QUOTE_CHARS).strip()
            if len(rem) < 2:
                continue
            if rem.isdigit():
                continue
            rem_nk = normalize_alias_key(rem)
            if rem_nk in parent_norm_set or rem_nk in protected_rem:
                continue
            if _PARENT_REM_GUARD_RE.match(rem):
                continue
            s = rem
            break
        # Re-strip trailing suffixes if parent-prefix stripping exposed one
        if suffix_pairs and normalize_alias_key(s) not in prot_set:
            orig_cjk2 = cjk_len(s)
            s_low = s.casefold()
            s_len = len(s)
            cand_pairs2 = suffix_by_last.get(s_low[-1], ()) if (suffix_by_last is not None and s_low) else suffix_pairs
            for sfx, sfx_low in cand_pairs2:
                if s_len > len(sfx) and s_low.endswith(sfx_low):
                    cand = s[: -len(sfx)].strip(" -_·/()（）" + _QUOTE_CHARS)
                    if cand and not (orig_cjk2 >= 2 and not has_latin(cand) and cjk_len(cand) < 2):
                        s = cand
                        break

    # Re-strip trailing suffixes if parent-prefix stripping exposed one, then check unknown sentinels
    s_nk = normalize_alias_key(s)
    if unknown_sentinels and s_nk in unknown_sentinels:
        return {"status": "missing", "value": None, "warning": "unknown_after_clean"}

    # Apply declarative valueMap (exact normalized lookup)
    if compiled_parse is not None:
        if compiled_parse.value_map_norm:
            hit = compiled_parse.value_map_norm.get(s_nk)
            if hit is not None:
                s = hit
                s_nk = normalize_alias_key(s)
    else:
        val_map = parse_cfg.get("valueMap") or {}
        if isinstance(val_map, dict) and val_map:
            norm_map = {normalize_alias_key(str(k)): str(v) for k, v in val_map.items() if str(k).strip()}
            hit = norm_map.get(s_nk)
            if hit is not None:
                s = hit
                s_nk = normalize_alias_key(s)

    # Check negative evidence contract when value is in allowNegativeValues
    if compiled_parse is not None:
        if compiled_parse.allow_negative_values and s_nk in compiled_parse.allow_negative_values:
            if compiled_parse.negative_evidence_tokens_loose:
                check_src = normalize_loose(span or str(raw_val))
                if not any(nt in check_src for nt in compiled_parse.negative_evidence_tokens_loose):
                    return {"status": "missing", "value": None, "warning": "unbacked_negative_value"}
    else:
        allowed_neg = {normalize_alias_key(str(x)) for x in (parse_cfg.get("allowNegativeValues") or []) if str(x).strip()}
        if s_nk in allowed_neg:
            neg_tokens = [str(t) for t in (parse_cfg.get("negativeEvidenceTokens") or []) if str(t).strip()]
            if neg_tokens:
                check_src = normalize_loose(span or str(raw_val))
                if not any(normalize_loose(t) in check_src for t in neg_tokens):
                    return {"status": "missing", "value": None, "warning": "unbacked_negative_value"}

    # Exact & regex rejects
    if reject_exact_set and s_nk in reject_exact_set:
        return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
    if compiled_parse is not None:
        for rrx in compiled_parse.reject_patterns:
            if rrx.search(s):
                return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
        if bool(parse_cfg.get("rejectDigits")) and _DIGIT_RE.search(s):
            return {"status": "missing", "value": None, "warning": "digits_rejected"}
        for erx in compiled_parse.exclude_patterns:
            if erx.search(s):
                return {"status": "missing", "value": None, "warning": f"excluded_pattern({s})"}
        if span:
            for esrx in compiled_parse.exclude_span_patterns:
                if esrx.search(span):
                    return {"status": "missing", "value": None, "warning": f"excluded_span_pattern({span})"}
            if compiled_parse.require_span_patterns:
                span_ctx = f"{source_field} {span}".strip() if source_field else span
                if not any(rx.search(span_ctx) for rx in compiled_parse.require_span_patterns):
                    return {"status": "missing", "value": None, "warning": f"missing_required_span_cue({span})"}
        if compiled_parse.include_patterns and not any(rx.search(s) for rx in compiled_parse.include_patterns):
            return {"status": "missing", "value": None, "warning": f"include_pattern_unmatched({s})"}
        return {"status": "ok", "value": s, "parsedValue": s, "warning": None}

    for rpat in parse_cfg.get("rejectPatterns") or []:
        if re.search(str(rpat), s, flags=re.IGNORECASE):
            return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}

    if bool(parse_cfg.get("rejectDigits")) and _DIGIT_RE.search(s):
        return {"status": "missing", "value": None, "warning": "digits_rejected"}

    # Exclude patterns (on value, and optional excludeSpanPatterns on span)
    for epat in parse_cfg.get("excludePatterns") or []:
        if re.search(str(epat), s, flags=re.IGNORECASE):
            return {"status": "missing", "value": None, "warning": f"excluded_pattern({s})"}
    if span:
        for espat in parse_cfg.get("excludeSpanPatterns") or []:
            if re.search(str(espat), span, flags=re.IGNORECASE):
                return {"status": "missing", "value": None, "warning": f"excluded_span_pattern({span})"}
        req_span_pats = [str(p) for p in (parse_cfg.get("requireSpanPatterns") or []) if str(p).strip()]
        if req_span_pats:
            span_ctx = f"{source_field} {span}".strip() if source_field else span
            if not any(re.search(rsp, span_ctx, flags=re.IGNORECASE) for rsp in req_span_pats):
                return {"status": "missing", "value": None, "warning": f"missing_required_span_cue({span})"}

    # Include patterns (if declared, value MUST match at least one pattern)
    inc_pats = [str(p) for p in (parse_cfg.get("includePatterns") or []) if str(p).strip()]
    if inc_pats and not any(re.search(ip, s, flags=re.IGNORECASE) for ip in inc_pats):
        return {"status": "missing", "value": None, "warning": f"include_pattern_unmatched({s})"}

    return {"status": "ok", "value": s, "parsedValue": s, "warning": None}


def extract_narrative_terms_from_text(
    text: str,
    rules: list[dict[str, Any]] | tuple[CompiledNarrativeRule, ...],
) -> list[str]:
    """Deterministically extract canonical atomic terms from narrative text using declarative regex rules."""
    clean = nfkc_clean(text)
    if not clean or not rules:
        return []
    found: list[str] = []
    seen: set[str] = set()
    first = rules[0]
    if isinstance(first, CompiledNarrativeRule):
        for crule in rules:
            if any(rx.search(clean) for rx in crule.patterns):  # type: ignore[union-attr]
                for t, tk in crule.targets:  # type: ignore[union-attr]
                    if tk and tk not in seen:
                        seen.add(tk)
                        found.append(t)
        return found
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        canon_list = rule.get("canonicals")
        if isinstance(canon_list, list):
            targets = [str(c).strip() for c in canon_list if str(c).strip()]
        else:
            c1 = str(rule.get("canonical") or "").strip()
            targets = [c1] if c1 else []
        if not targets:
            continue
        matched = False
        for pat in rule.get("patterns") or []:
            if pat and re.search(str(pat), clean, flags=re.IGNORECASE):
                matched = True
                break
        if matched:
            for t in targets:
                tk = normalize_alias_key(t, strip_punctuation=True)
                if tk and tk not in seen:
                    seen.add(tk)
                    found.append(t)
    return found


def parse_multi_value_slot(
    raw_vals: Any,
    parse_cfg: dict[str, Any],
    *,
    unknown_sentinels: frozenset[str],
    default_negative_sentinels: frozenset[str],
    explicit_other_tokens: frozenset[str],
    compiled_parse: CompiledAttrParse | None = None,
) -> list[str]:
    """Deterministically extract atomic multi-value items, cleaning narrative clauses via config rules."""
    if raw_vals is None:
        return []
    items_in = raw_vals if isinstance(raw_vals, list) else [raw_vals]
    if compiled_parse is not None:
        splitter = compiled_parse.multi_splitter
        reject_exact: Any = compiled_parse.reject_exact_values
        known_atomic: Any = compiled_parse.known_atomic_map
        val_map: Any = compiled_parse.value_map_norm
        narrative_rules: Any = compiled_parse.narrative_term_rules
    else:
        delims = [str(d) for d in (parse_cfg.get("splitDelimiters") or ["/", "／", "、", ",", "，", ";", "；", "·"]) if str(d)]
        split_ws = bool(parse_cfg.get("splitOnWhitespace", False))
        if split_ws and " " not in delims:
            delims.append(" ")
        pat = "|".join(re.escape(d) for d in delims)
        splitter = re.compile(rf"\s*(?:{pat})\s*") if pat else None
        reject_exact = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
        known_atomic = {
            normalize_alias_key(str(x)): str(x).strip()
            for x in (parse_cfg.get("knownAtomicTerms") or [])
            if str(x).strip()
        }
        raw_vmap = parse_cfg.get("valueMap") or {}
        val_map = (
            {normalize_alias_key(str(k)): str(v).strip() for k, v in raw_vmap.items() if str(k).strip() and str(v).strip()}
            if isinstance(raw_vmap, dict)
            else {}
        )
        narrative_rules = [r for r in (parse_cfg.get("narrativeTermRules") or []) if isinstance(r, dict)]
    drop_long_len = int(parse_cfg.get("dropUnmatchedLongClauseLen") or 0)

    out: list[str] = []
    seen: set[str] = set()

    def _emit(tok: str) -> None:
        if not tok:
            return
        nk = normalize_alias_key(tok)
        if nk in reject_exact:
            return
        if is_unknown_value(
            tok,
            unknown_sentinels=unknown_sentinels,
            default_negative_sentinels=default_negative_sentinels,
            attr_parse_cfg=parse_cfg,
            compiled_parse=compiled_parse,
        ) or is_explicit_other(tok, explicit_other_tokens):
            return
        dk = normalize_alias_key(tok, strip_punctuation=True)
        if dk and dk not in seen:
            seen.add(dk)
            out.append(tok)

    for entry in items_in:
        s = nfkc_clean(entry)
        if not s:
            continue
        # First check exact match on the unsplit entry (e.g. "A/B" before splitting "/")
        nk_full = normalize_alias_key(s)
        if nk_full in val_map:
            v_mapped = str(val_map[nk_full]).strip()
            if v_mapped:
                _emit(v_mapped)
                continue
        if nk_full in known_atomic:
            _emit(known_atomic[nk_full])
            continue

        pieces = splitter.split(s) if splitter is not None else [s]
        for piece in pieces:
            clean = piece.strip(" .。:：()（）" + _QUOTE_CHARS)
            if not clean:
                continue
            nk = normalize_alias_key(clean)
            if nk in reject_exact:
                continue
            if is_unknown_value(
                clean,
                unknown_sentinels=unknown_sentinels,
                default_negative_sentinels=default_negative_sentinels,
                attr_parse_cfg=parse_cfg,
                compiled_parse=compiled_parse,
            ) or is_explicit_other(clean, explicit_other_tokens):
                continue
            if nk in val_map:
                v_mapped = str(val_map[nk]).strip()
                if v_mapped:
                    _emit(v_mapped)
                    continue
            if nk in known_atomic:
                _emit(known_atomic[nk])
                continue
            if narrative_rules:
                extracted = extract_narrative_terms_from_text(clean, narrative_rules)
                if extracted:
                    for term in extracted:
                        _emit(term)
                    continue
                if drop_long_len > 0 and (len(clean) > drop_long_len or any(ch in clean for ch in "()（）。：:")):
                    continue
            _emit(clean)
    return out


def is_coarse_value(
    val: str,
    parse_cfg: dict[str, Any],
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> bool:
    """Return True if `val` is declared coarse/refinable in `parse_cfg.coarseValues`."""
    clean = nfkc_clean(val)
    if not clean:
        return False
    if compiled_parse is not None:
        return normalize_alias_key(clean) in compiled_parse.coarse_values
    coarse = {normalize_alias_key(str(x)) for x in (parse_cfg.get("coarseValues") or []) if str(x).strip()}
    return normalize_alias_key(clean) in coarse


def check_refinement_relation(
    structured_val: str,
    text_val: str,
    parse_cfg: dict[str, Any],
    *,
    compiled_parse: CompiledAttrParse | None = None,
) -> str:
    """Determine whether `text_val` refines `structured_val`: returns 'same' | 'refines' | 'conflict'."""
    s_norm = normalize_loose(structured_val)
    t_norm = normalize_loose(text_val)
    if not s_norm or not t_norm:
        return "conflict"
    if s_norm == t_norm:
        return "same"

    # Reject non-refining adjectival suffixes/values if configured
    if compiled_parse is not None:
        if compiled_parse.reject_refinement_values and normalize_alias_key(text_val) in compiled_parse.reject_refinement_values:
            return "conflict"
        if compiled_parse.reject_refinement_suffixes:
            t_clean = nfkc_clean(text_val)
            for rs in compiled_parse.reject_refinement_suffixes:
                if t_clean.endswith(rs) and normalize_loose(t_clean[: -len(rs)]) == s_norm:
                    return "same"
        for fh_l, ch_pairs in compiled_parse.refinement_families_norm:
            if fh_l == s_norm:
                for _orig, ch_norm in ch_pairs:
                    if ch_norm and (ch_norm == t_norm or ch_norm in t_norm):
                        return "refines"
    else:
        reject_ref_vals = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectRefinementValues") or []) if str(x).strip()}
        if normalize_alias_key(text_val) in reject_ref_vals:
            return "conflict"
        t_clean = nfkc_clean(text_val)
        for rsfx in parse_cfg.get("rejectRefinementSuffixes") or []:
            rs = str(rsfx).strip()
            if rs and t_clean.endswith(rs) and normalize_loose(t_clean[: -len(rs)]) == s_norm:
                return "same"

        # 1. Explicit refinementFamilies declaration in config
        families = parse_cfg.get("refinementFamilies") or {}
        if isinstance(families, dict):
            for fam_head, children in families.items():
                if normalize_loose(str(fam_head)) == s_norm:
                    for ch in children or []:
                        ch_norm = normalize_loose(str(ch))
                        if ch_norm and (ch_norm == t_norm or ch_norm in t_norm):
                            return "refines"

    # 2. Structural substring refinement (e.g. text adds a prefix/grade/qualifier onto the coarse term)
    if len(s_norm) >= 1 and s_norm in t_norm and len(t_norm) > len(s_norm):
        return "refines"

    return "conflict"


def derive_coarse_category(
    source_val: str,
    parse_cfg: dict[str, Any],
    *,
    compiled_parse: CompiledAttrParse | None = None,
    compiled_rules: tuple[CompiledCoarseRule, ...] | None = None,
) -> str | None:
    """Deterministically map a specific value to a coarse category via `parse_cfg.coarseCategoryRules`."""
    s = nfkc_clean(source_val)
    if not s:
        return None
    if compiled_rules is not None:
        if compiled_parse is not None:
            for skip_rx in compiled_parse.exclude_from_coarse_patterns:
                if skip_rx.search(s):
                    return None
        norm_s = normalize_alias_key(s)
        for crule in compiled_rules:
            if crule.exact_set and norm_s in crule.exact_set:
                return crule.category
        for crule in compiled_rules:
            for rx in crule.patterns:
                if rx.search(s):
                    return crule.category
        return None
    if compiled_parse is not None:
        for skip_rx in compiled_parse.exclude_from_coarse_patterns:
            if skip_rx.search(s):
                return None
        norm_s = normalize_alias_key(s)
        for crule in compiled_parse.coarse_category_rules:
            if crule.exact_set and norm_s in crule.exact_set:
                return crule.category
        for crule in compiled_parse.coarse_category_rules:
            for rx in crule.patterns:
                if rx.search(s):
                    return crule.category
        return None
    for skip_pat in parse_cfg.get("excludeFromCoarsePatterns") or []:
        if skip_pat and re.search(str(skip_pat), s, flags=re.IGNORECASE):
            return None
    norm_s = normalize_alias_key(s)
    rules = parse_cfg.get("coarseCategoryRules") or []
    # Pass 1: exact normalized matches
    for rule in rules:
        cat = str(rule.get("category") or "").strip()
        if not cat:
            continue
        exact_set = {normalize_alias_key(str(x)) for x in (rule.get("exact") or []) if str(x).strip()}
        if norm_s in exact_set:
            return cat
    # Pass 2: regex patterns
    for rule in rules:
        cat = str(rule.get("category") or "").strip()
        if not cat:
            continue
        for pat in rule.get("patterns") or []:
            if re.search(str(pat), s, flags=re.IGNORECASE):
                return cat
    return None


def resolve_trailing_slot_override(
    field_text: str,
    rule_cfg: dict[str, Any],
    lookup_fn: Any,
    *,
    fold_fn: Any = None,
    compiled_override: CompiledTrailingSlotOverride | None = None,
) -> tuple[str, str] | None:
    """Resolve an explicit single-concept trailing slot token from a whitespace-tokenized title.

    Walks tokens from right to left, skipping declared metadata suffixes (gender/season/code/size),
    and inspects the first substantive slot token. Returns `(canonical_label, raw_token)` iff that
    slot resolves to a single concept NOT in `triggerConceptIds`; returns None otherwise.
    """
    clean = nfkc_clean(field_text)
    if fold_fn is not None and clean:
        clean = fold_fn(clean)
    if not clean:
        return None
    tokens = [tok.strip(" ,，;；:：()（）[]【】" + _QUOTE_CHARS) for tok in clean.split() if tok.strip()]
    if len(tokens) < 2:
        return None

    if compiled_override is not None:
        ignore_exact: Any = compiled_override.ignore_exact
        ignore_res: Any = compiled_override.ignore_res
        trigger_cids: Any = compiled_override.trigger_cids
        max_scan = compiled_override.max_scan
    else:
        ignore_exact = {normalize_alias_key(str(t)) for t in (rule_cfg.get("ignoreTrailingTokens") or []) if str(t).strip()}
        ignore_res = [re.compile(str(p), re.IGNORECASE) for p in (rule_cfg.get("ignoreTrailingRegexes") or []) if str(p).strip()]
        trigger_cids = {str(c).strip() for c in (rule_cfg.get("triggerConceptIds") or []) if str(c).strip()}
        max_scan = int(rule_cfg.get("maxTrailingTokensScan") or 6)

    scanned = 0
    for tok in reversed(tokens[1:]):
        if not tok:
            continue
        scanned += 1
        if scanned > max_scan:
            break
        nk = normalize_alias_key(tok)
        if nk in ignore_exact or any(rx.fullmatch(tok) for rx in ignore_res):
            continue
        hit = lookup_fn(tok)
        if hit is not None and hit.matched and hit.concept_id:
            if hit.concept_id in trigger_cids:
                return None
            return str(hit.canonical_label or tok), tok
        # First non-ignored token from the right is not a valid slot value -> do not search deeper into description
        return None
    return None
