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
_STRICT_NUM_RE = re.compile(r"^\d+(?:,\d{3})*(?:\.\d+)?$")


def nfkc_clean(val: Any) -> str:
    if val is None:
        return ""
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", str(val))).strip()


_DIM_MULT_RE = re.compile(r"(?<=[\d\u4e00-\u9fffa-zA-Z])\s*[xX×*＊]\s*(?=\d)")


def normalize_loose(text: str) -> str:
    """NFKC + casefold + normalize dimension multipliers + strip whitespace/punctuation."""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    s = _DIM_MULT_RE.sub("*", s)
    return _NON_ALNUM_CJK_RE.sub("", s)


def normalize_punct_space(text: str) -> str:
    """NFKC + casefold + normalize axis multipliers, punctuation spacing, and whitespace."""
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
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


def _span_in_single_text(span: str, field_text: str) -> bool:
    """Tolerant substring verification inside ONE field (whitespace/full-halfwidth/punct tolerant)."""
    if not span or not field_text:
        return False
    clean_span = nfkc_clean(span)
    clean_field = nfkc_clean(field_text)
    if clean_span in clean_field:
        return True
    if normalize_punct_space(clean_span) in normalize_punct_space(clean_field):
        return True
    loose_span = normalize_loose(clean_span)
    loose_field = normalize_loose(clean_field)
    if loose_span and loose_span in loose_field:
        return True
    # Allow multi-segment spans (e.g. comma/slash separated inside the same field) when every token appears in that field
    parts = [p for p in re.split(r"[\s,，、;；/|｜+＋]+", clean_span) if len(normalize_loose(p)) >= 1]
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
        if _span_in_single_text(clean_span, field_texts[src_key]):
            return True, src_key, False, "direct_field_match"

    # 2. Parent/prefix field match (e.g. model wrote "properties_map" while flattened key is "properties_map.X")
    if src_key:
        prefix = f"{src_key}."
        for fk, ftxt in field_texts.items():
            if fk.startswith(prefix) and _span_in_single_text(clean_span, ftxt):
                return True, fk, False, "nested_field_match"
        # Also tolerate case/whitespace mismatch in field name
        norm_src = normalize_loose(src_key)
        for fk, ftxt in field_texts.items():
            if normalize_loose(fk) == norm_src and _span_in_single_text(clean_span, ftxt):
                return True, fk, False, "normalized_field_name_match"

    # 3. Same-record whitelisted field fallback (strictly within ONE field)
    if allow_fallback:
        for fk, ftxt in field_texts.items():
            if _span_in_single_text(clean_span, ftxt):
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
    unit_conversions: dict[str, Decimal],
    preserve_units: set[str],
    target_unit: str,
) -> tuple[str | None, Decimal | None, str]:
    """Resolve `(resolved_unit, factor, source_unit)` or `(None, None, raw_unit)` if unknown."""
    u_clean = unicodedata.normalize("NFKC", str(raw_unit or "")).strip()
    u_key = u_clean.casefold()
    if not u_key:
        return None, None, ""
    # Preserve-units check (exact or longest prefix)
    for pu in sorted(preserve_units, key=len, reverse=True):
        if u_key == pu.casefold() or u_key.startswith(pu.casefold()):
            return pu, Decimal("1"), pu
    if u_key in unit_conversions:
        return target_unit or u_clean, unit_conversions[u_key], u_clean
    if target_unit and u_key == target_unit.casefold():
        return target_unit, Decimal("1"), u_clean
    # Prefix match for trailing non-unit qualifier words (longest unit first)
    for cand in sorted(unit_conversions.keys(), key=len, reverse=True):
        if cand and u_key.startswith(cand):
            return target_unit or cand, unit_conversions[cand], cand
    return None, None, u_clean


def parse_decimal_measure(
    raw_val: Any,
    parse_cfg: dict[str, Any],
    *,
    implied_unit: str = "",
) -> dict[str, Any]:
    """Parse scalar or multi-axis numeric measurements using Decimal with strict unit provenance."""
    measure_kind = str(parse_cfg.get("measureKind") or "scalar").strip().lower()
    target_unit = str(parse_cfg.get("targetUnit") or "").strip()
    require_unit = bool(parse_cfg.get("requireUnit", True))
    min_val = _to_decimal(str(parse_cfg["minValue"])) if parse_cfg.get("minValue") is not None else None
    max_val = _to_decimal(str(parse_cfg["maxValue"])) if parse_cfg.get("maxValue") is not None else None
    max_decimals = parse_cfg.get("maxDecimals")
    axis_joiner = str(parse_cfg.get("axisJoiner") or "×")
    min_axes = int(parse_cfg.get("minAxes") or 1)
    max_axes = int(parse_cfg.get("maxAxes") or (1 if measure_kind == "scalar" else 3))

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

    s = nfkc_clean(raw_val)
    if not s:
        return {"status": "missing", "value": None, "parsedValue": None, "warning": "empty_measure"}

    raw_axes: list[tuple[Decimal, str, str]] = []  # (num, unit_str, axis_name)

    if measure_kind == "multi_axis":
        axis_order = [str(a) for a in (parse_cfg.get("axisOrder") or [])]
        axis_labels = parse_cfg.get("axisLabels") or {}

        # 1. Try labeled axes extraction first
        labeled_hits: dict[str, tuple[Decimal, str]] = {}
        if axis_order and isinstance(axis_labels, dict) and axis_labels:
            trailing_u = ""
            m_end = re.search(r"([a-zA-Z\u4e00-\u9fff]+)\s*$", s)
            if m_end:
                ru_check, _, _ = _resolve_unit(
                    m_end.group(1),
                    unit_conversions=unit_conversions,
                    preserve_units=preserve_units,
                    target_unit=target_unit,
                )
                if ru_check is not None:
                    trailing_u = m_end.group(1)

            # Collect ALL distinct label matches with their positions so secondary aliases
            # (e.g. two distinct labels mapped to the same axis when another axis is empty) never overwrite each other.
            all_label_matches: list[tuple[str, str, int, Decimal, str]] = []
            for axis_key in axis_order:
                labels = [str(x).strip() for x in (axis_labels.get(axis_key) or []) if str(x).strip()]
                if not labels:
                    continue
                lbl_pat = "|".join(re.escape(lb) for lb in sorted(labels, key=len, reverse=True))
                for m in re.finditer(
                    rf"(?:^|[\s×xX*＊,，;/])({lbl_pat})\s*[:：=]?\s*(\d+(?:,\d{{3}})*(?:\.\d+)?)\s*([a-zA-Z\u4e00-\u9fff]*)",
                    s,
                    flags=re.IGNORECASE,
                ):
                    dv = _to_decimal(m.group(2))
                    if dv is None:
                        continue
                    u_tok = m.group(3).strip()
                    ru_tok, _, _ = _resolve_unit(
                        u_tok,
                        unit_conversions=unit_conversions,
                        preserve_units=preserve_units,
                        target_unit=target_unit,
                    )
                    u_final = u_tok if ru_tok is not None else trailing_u
                    all_label_matches.append((axis_key, m.group(1).strip(), m.start(), dv, u_final))

            # Deduplicate by start position, then assign to axes preserving distinct labels
            seen_pos: set[int] = set()
            overflow_matches: list[tuple[str, str, int, Decimal, str]] = []
            for axis_key, lbl_str, pos, dv, u_final in sorted(all_label_matches, key=lambda x: x[2]):
                if pos in seen_pos:
                    continue
                seen_pos.add(pos)
                if axis_key not in labeled_hits:
                    labeled_hits[axis_key] = (dv, u_final)
                else:
                    overflow_matches.append((axis_key, lbl_str, pos, dv, u_final))
            # If an axis had two distinct labeled measurements while another canonical axis is empty,
            # shift into the empty axis slot preserving natural left-to-right axis order.
            if overflow_matches:
                empty_axes = [ak for ak in axis_order if ak not in labeled_hits]
                for idx_ov, (orig_ak, _lbl_str, _pos, dv, u_final) in enumerate(overflow_matches):
                    if idx_ov < len(empty_axes):
                        target_empty = empty_axes[idx_ov]
                        if axis_order.index(target_empty) < axis_order.index(orig_ak):
                            labeled_hits[target_empty] = labeled_hits[orig_ak]
                            labeled_hits[orig_ak] = (dv, u_final)
                        else:
                            labeled_hits[target_empty] = (dv, u_final)

            if labeled_hits:
                for ak in axis_order:
                    if ak in labeled_hits:
                        dv, u_str = labeled_hits[ak]
                        raw_axes.append((dv, u_str, ak))

        # 2. Fallback: unlabeled separated axes (e.g. "41.00 u x 47.40 u", "10.5x22x7.5u", "40u")
        if not raw_axes:
            tokens = [t.strip() for t in _AXIS_SEP_RE.split(s) if t.strip()]
            parsed_toks: list[tuple[Decimal, str]] = []
            for tok in tokens:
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
                        )
                        if ru is not None:
                            shared_u = u_cand
                            break
                for idx, (dv, u_cand) in enumerate(parsed_toks):
                    ak = axis_order[idx] if idx < len(axis_order) else f"axis_{idx}"
                    raw_axes.append((dv, u_cand or shared_u, ak))
    else:
        # Scalar measurement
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
    parsed = parse_decimal_measure(raw_expr, parse_cfg, implied_unit=implied_unit)
    if parsed.get("status") != "ok":
        return None
    parsed["sourceFields"] = used_fields
    parsed["rawSpan"] = raw_expr
    return parsed


def parse_pattern_value(raw_val: Any, parse_cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate structured pattern attributes (e.g., codes/seasons/sizes) purely from config regexes."""
    s = nfkc_clean(raw_val)
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_pattern"}
    s = s.strip(_QUOTE_CHARS + " ")
    if parse_cfg.get("uppercase"):
        # Uppercase ASCII letters while keeping non-ASCII exact
        s = "".join(ch.upper() if ("a" <= ch <= "z") else ch for ch in s)
    reject_exact = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    if normalize_alias_key(s) in reject_exact:
        return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
    for rpat in parse_cfg.get("rejectPatterns") or []:
        if re.search(str(rpat), s, flags=re.IGNORECASE):
            return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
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
) -> dict[str, Any]:
    """Deterministic identifier cleaner preserving case contract, leading zeros, and hyphens."""
    s = nfkc_clean(raw_val)
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_identifier"}
    s = _TRAILING_BALANCED_PAREN_RE.sub("", s).strip()
    s = _TRAILING_OPEN_PAREN_RE.sub("", s).strip()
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
    if not from_structured and (parse_cfg.get("rejectMultiWordAlphaPhrase") or parse_cfg.get("rejectMultiWordLowercasePhrase")):
        ws_tokens = [tok for tok in s.split() if tok]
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
    if parse_cfg.get("requireDigit", True) and not _DIGIT_RE.search(s):
        return {"status": "missing", "value": None, "warning": "digit_required"}
    if parse_cfg.get("uppercase", True) and not has_cjk(s):
        s = s.upper()
    for rpat in parse_cfg.get("rejectPatterns") or []:
        if re.search(str(rpat), s, flags=re.IGNORECASE):
            return {"status": "missing", "value": None, "warning": f"rejected_pattern({s})"}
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
) -> dict[str, Any]:
    """Apply declarative cleaners, value maps, include/exclude regexes, and suffix strippers."""
    s = nfkc_clean(raw_val)
    if not s:
        return {"status": "missing", "value": None, "warning": "empty_text"}

    if parse_cfg.get("stripQuotes"):
        s = s.strip(_QUOTE_CHARS + " ").strip()
    if parse_cfg.get("preferBilingualChinese"):
        s = split_bilingual_prefer_cjk(s)

    # Strip configured suffixes iteratively (guarding against stripping >=2 CJK chars down to 1 char)
    suffixes = [str(x).strip() for x in (parse_cfg.get("stripSuffixes") or []) if str(x).strip()]
    if suffixes:
        orig_cjk = cjk_len(s)
        changed = True
        while changed:
            changed = False
            for sfx in sorted(suffixes, key=len, reverse=True):
                if len(s) > len(sfx) and s.casefold().endswith(sfx.casefold()):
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

    if parse_cfg.get("stripParentAttrPrefix") and parent_values:
        for pfx in sorted({nfkc_clean(p) for p in parent_values if nfkc_clean(p)}, key=len, reverse=True):
            if len(s) > len(pfx) and s.casefold().startswith(pfx.casefold()):
                rem = s[len(pfx):].lstrip(" -_·/()（）" + _QUOTE_CHARS).strip()
                if len(rem) >= 2:
                    s = rem
                    break

    # Apply declarative valueMap (exact normalized lookup)
    val_map = parse_cfg.get("valueMap") or {}
    if isinstance(val_map, dict) and val_map:
        norm_map = {normalize_alias_key(str(k)): str(v) for k, v in val_map.items() if str(k).strip()}
        hit = norm_map.get(normalize_alias_key(s))
        if hit is not None:
            s = hit

    # Check negative evidence contract when value is in allowNegativeValues
    allowed_neg = {normalize_alias_key(str(x)) for x in (parse_cfg.get("allowNegativeValues") or []) if str(x).strip()}
    if normalize_alias_key(s) in allowed_neg:
        neg_tokens = [str(t) for t in (parse_cfg.get("negativeEvidenceTokens") or []) if str(t).strip()]
        if neg_tokens:
            check_src = normalize_loose(span or str(raw_val))
            if not any(normalize_loose(t) in check_src for t in neg_tokens):
                return {"status": "missing", "value": None, "warning": "unbacked_negative_value"}

    # Exact & regex rejects
    reject_exact = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    if normalize_alias_key(s) in reject_exact:
        return {"status": "missing", "value": None, "warning": f"rejected_exact({s})"}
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


def parse_multi_value_slot(
    raw_vals: Any,
    parse_cfg: dict[str, Any],
    *,
    unknown_sentinels: frozenset[str],
    default_negative_sentinels: frozenset[str],
    explicit_other_tokens: frozenset[str],
) -> list[str]:
    """Deterministically extract atomic multi-value items without splitting prose on whitespace."""
    if raw_vals is None:
        return []
    items_in = raw_vals if isinstance(raw_vals, list) else [raw_vals]
    delims = [str(d) for d in (parse_cfg.get("splitDelimiters") or ["/", "／", "、", ",", "，", ";", "；", "·"]) if str(d)]
    split_ws = bool(parse_cfg.get("splitOnWhitespace", False))
    if split_ws and " " not in delims:
        delims.append(" ")
    pat = "|".join(re.escape(d) for d in delims)
    splitter = re.compile(rf"\s*(?:{pat})\s*") if pat else None

    # Multi-value rejectExactValues support
    reject_exact = {normalize_alias_key(str(x)) for x in (parse_cfg.get("rejectExactValues") or []) if str(x).strip()}
    out: list[str] = []
    seen: set[str] = set()
    for entry in items_in:
        s = nfkc_clean(entry)
        if not s:
            continue
        pieces = splitter.split(s) if splitter is not None else [s]
        for piece in pieces:
            clean = piece.strip(" .。:：()（）" + _QUOTE_CHARS)
            if not clean:
                continue
            if normalize_alias_key(clean) in reject_exact:
                continue
            if is_unknown_value(
                clean,
                unknown_sentinels=unknown_sentinels,
                default_negative_sentinels=default_negative_sentinels,
                attr_parse_cfg=parse_cfg,
            ):
                continue
            if is_explicit_other(clean, explicit_other_tokens):
                continue
            k = normalize_alias_key(clean, strip_punctuation=True)
            if k and k not in seen:
                seen.add(k)
                out.append(clean)
    return out


def is_coarse_value(val: str, parse_cfg: dict[str, Any]) -> bool:
    """Return True if `val` is declared coarse/refinable in `parse_cfg.coarseValues`."""
    clean = nfkc_clean(val)
    if not clean:
        return False
    coarse = {normalize_alias_key(str(x)) for x in (parse_cfg.get("coarseValues") or []) if str(x).strip()}
    return normalize_alias_key(clean) in coarse


def check_refinement_relation(
    structured_val: str,
    text_val: str,
    parse_cfg: dict[str, Any],
) -> str:
    """Determine whether `text_val` refines `structured_val`: returns 'same' | 'refines' | 'conflict'."""
    s_norm = normalize_loose(structured_val)
    t_norm = normalize_loose(text_val)
    if not s_norm or not t_norm:
        return "conflict"
    if s_norm == t_norm:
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


def derive_coarse_category(source_val: str, parse_cfg: dict[str, Any]) -> str | None:
    """Deterministically map a specific value to a coarse category via `parse_cfg.coarseCategoryRules`."""
    s = nfkc_clean(source_val)
    if not s:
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
