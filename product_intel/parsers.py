"""Deterministic attribute value parsing, unit conversion, composite splitting, and alias normalization.

Zero hardcoded business categories or attribute codes: every rule is driven
strictly by the attribute's `valueType` and `parseConfig`.
"""

from __future__ import annotations

import re
from typing import Any
import unicodedata

try:
    from pypinyin import lazy_pinyin as _lazy_pinyin
except Exception:  # pragma: no cover - optional fallback
    _lazy_pinyin = None


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_RE = re.compile(r"[\s\-_/.,;:()\[\]{}'\"`~!@#$%^&*+=|\\<>?，。、；：（）【】《》“”‘’·—]+")
_SPACE_RE = re.compile(r"\s+")
_NUM_UNIT_RE = re.compile(
    r"(?P<num>[-+]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>[a-zA-Z%°℃℉µμ\u4e00-\u9fff/·^0-9]*)"
)
_DIM_PAIR_UNIT_RE = re.compile(
    r"(?P<num1>[-+]?\d+(?:,\d{3})*(?:\.\d+)?)\s*[xX×*]\s*[-+]?\d+(?:,\d{3})*(?:\.\d+)?\s*(?P<unit>[a-zA-Z%°℃℉µμ\u4e00-\u9fff/·^]*)"
)
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9_]+")


def normalize_alias_key(text: str | None, *, strip_punctuation: bool = False) -> str:
    """Normalize a string for exact dictionary / alias lookup."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    if not s.isascii():
        s = unicodedata.normalize("NFKC", s)
    s = s.strip()
    if not s:
        return ""
    if strip_punctuation:
        s = _PUNCT_RE.sub("", s)
    elif "  " in s or "\t" in s or "\n" in s or "\r" in s or not s.isascii():
        s = " ".join(s.split())
    return s.casefold()


def slugify_code(raw: str, fallback: str = "attr") -> str:
    """Turn arbitrary attribute/group code into a clean lowercase snake_case identifier."""
    s = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if s and _lazy_pinyin is not None and _CJK_RE.search(s):
        parts: list[str] = []
        for tok in _lazy_pinyin(s):
            t = tok.strip().lower()
            if t:
                parts.append(t)
        s = "_".join(parts)
    else:
        s = s.lower()
    s = re.sub(r"[\s\-./]+", "_", s)
    s = _SLUG_INVALID_RE.sub("", s).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s:
        return fallback
    if s[0].isdigit():
        s = f"{fallback}_{s}"
    return s[:64]


def _parse_single_numeric(raw_val: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    target_unit = str(cfg.get("targetUnit") or cfg.get("unit") or "").strip()
    raw_conversions = cfg.get("unitConversions") or {}
    conversions: dict[str, float] = {}
    if isinstance(raw_conversions, dict):
        for u, factor in raw_conversions.items():
            try:
                conversions[unicodedata.normalize("NFKC", str(u)).strip().casefold()] = float(factor)
            except (TypeError, ValueError):
                continue

    min_val = cfg.get("minValue")
    max_val = cfg.get("maxValue")
    decimals = cfg.get("decimals")

    num_val: float | None = None
    source_unit = ""

    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        num_val = float(raw_val)
    elif isinstance(raw_val, dict):
        # Accept pre-structured numeric dict like {"value": 4.2, "unit": "cm"}
        v = raw_val.get("value")
        if v is not None:
            try:
                num_val = float(str(v).replace(",", ""))
            except (TypeError, ValueError):
                num_val = None
        source_unit = str(raw_val.get("unit") or "").strip()
    else:
        s = unicodedata.normalize("NFKC", str(raw_val or "")).strip()
        m_dim = _DIM_PAIR_UNIT_RE.search(s)
        if m_dim:
            try:
                num_val = float(m_dim.group("num1").replace(",", ""))
                source_unit = (m_dim.group("unit") or "").strip()
            except ValueError:
                num_val = None
        else:
            m = _NUM_UNIT_RE.search(s)
            if m:
                try:
                    num_val = float(m.group("num").replace(",", ""))
                    source_unit = (m.group("unit") or "").strip()
                except ValueError:
                    num_val = None

    if num_val is None:
        return {
            "rawValue": raw_val,
            "normalizedValue": str(raw_val or "").strip(),
            "parsedValue": None,
            "status": "ambiguous",
            "warning": "numeric_parse_failed",
        }

    unit_key = unicodedata.normalize("NFKC", source_unit).strip().casefold()
    factor = 1.0
    resolved_unit = target_unit or source_unit
    conversion_matched = False

    if unit_key and unit_key in conversions:
        factor = conversions[unit_key]
        conversion_matched = True
    elif unit_key and target_unit and unit_key == target_unit.casefold():
        factor = 1.0
        conversion_matched = True
    elif not unit_key:
        factor = 1.0
    elif conversions:
        # Try matching prefix of unit_key (e.g. "cm左右" -> "cm"), longest unit first
        for cand_unit in sorted(conversions.keys(), key=len, reverse=True):
            if cand_unit and unit_key.startswith(cand_unit):
                factor = conversions[cand_unit]
                source_unit = cand_unit
                conversion_matched = True
                break

    converted = num_val * factor
    if decimals is not None:
        try:
            converted = round(converted, int(decimals))
        except (TypeError, ValueError):
            pass
    else:
        # Clean floating point noise like 4.2 * 10 = 42.00000000000001
        converted = round(converted, 6)
        if converted == int(converted):
            converted = float(int(converted))

    status = "ok"
    warning: str | None = None
    if min_val is not None:
        try:
            if converted < float(min_val):
                status = "unit_suspect"
                warning = f"value_below_min ({converted} < {min_val})"
        except (TypeError, ValueError):
            pass
    if max_val is not None and status == "ok":
        try:
            if converted > float(max_val):
                status = "unit_suspect"
                warning = f"value_above_max ({converted} > {max_val})"
        except (TypeError, ValueError):
            pass
    if source_unit and target_unit and not conversion_matched and conversions and status == "ok":
        status = "unit_suspect"
        warning = f"unknown_unit ({source_unit})"

    fmt_num = str(int(converted)) if converted == int(converted) else f"{converted:g}"
    norm_str = f"{fmt_num}{resolved_unit}" if resolved_unit else fmt_num

    return {
        "rawValue": raw_val,
        "normalizedValue": norm_str,
        "parsedValue": {
            "value": converted,
            "unit": resolved_unit,
            "sourceValue": num_val,
            "sourceUnit": source_unit or resolved_unit,
            "factor": factor,
        },
        "status": status,
        "warning": warning,
    }


def _parse_composite(raw_val: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    raw_sub_defs = cfg.get("subFields") or []
    sub_defs: list[dict[str, Any]] = []
    if isinstance(raw_sub_defs, list):
        for item in raw_sub_defs:
            if isinstance(item, dict):
                sub_defs.append(item)
            elif isinstance(item, str) and item.strip():
                key = item.strip()
                sub_defs.append({"key": key, "label": key})
    if not sub_defs:
        text = str(raw_val or "").strip()
        return {
            "rawValue": raw_val,
            "normalizedValue": text,
            "parsedValue": raw_val if isinstance(raw_val, dict) else {"raw": text},
            "status": "ok" if text else "missing",
            "warning": None,
        }

    default_unit = str(cfg.get("targetUnit") or cfg.get("unit") or "").strip()
    default_conversions = cfg.get("unitConversions") if isinstance(cfg.get("unitConversions"), dict) else {}

    extracted_parts: dict[str, Any] = {}
    if isinstance(raw_val, dict):
        for sd in sub_defs:
            key = str(sd.get("key") or "").strip()
            label = str(sd.get("label") or "").strip()
            if not key:
                continue
            if key in raw_val:
                extracted_parts[key] = raw_val[key]
            elif label and label in raw_val:
                extracted_parts[key] = raw_val[label]
    else:
        raw_str = unicodedata.normalize("NFKC", str(raw_val or "")).strip()
        # First try labeled matches (e.g. "长12cm 宽8cm 高5cm" or "L:12 W:8 H:5")
        matched_labeled = False
        for sd in sub_defs:
            key = str(sd.get("key") or "").strip()
            label = str(sd.get("label") or "").strip()
            aliases = [a for a in [label, key, *(sd.get("aliases") or [])] if a]
            if not aliases:
                continue
            alias_pat = "|".join(re.escape(str(a)) for a in aliases)
            m = re.search(
                rf"(?:{alias_pat})\s*[:：=]?\s*([-+]?\d+(?:\.\d+)?\s*[a-zA-Z\u4e00-\u9fff]*)",
                raw_str,
                flags=re.IGNORECASE,
            )
            if m:
                extracted_parts[key] = m.group(1).strip()
                matched_labeled = True

        # Fallback: split by separator (x, ×, *, X, by, /) and carry trailing unit across values
        if not matched_labeled:
            sep_pat = str(cfg.get("separatorPattern") or r"\s*(?:[xX×*／/]|by)\s*")
            tokens = [tok.strip() for tok in re.split(sep_pat, raw_str) if tok.strip()]
            # Detect a shared trailing unit on the last token (e.g. "12x8x5 cm")
            shared_unit = ""
            if tokens:
                m_last = _NUM_UNIT_RE.search(tokens[-1])
                if m_last and m_last.group("unit"):
                    shared_unit = m_last.group("unit").strip()
            for idx, sd in enumerate(sub_defs):
                key = str(sd.get("key") or "").strip()
                if not key or idx >= len(tokens):
                    continue
                tok = tokens[idx]
                m_tok = _NUM_UNIT_RE.search(tok)
                if m_tok and not m_tok.group("unit") and shared_unit:
                    tok = f"{tok}{shared_unit}"
                extracted_parts[key] = tok

    parsed_sub: dict[str, Any] = {}
    warnings: list[str] = []
    worst_status = "ok"
    norm_pieces: list[str] = []

    for sd in sub_defs:
        key = str(sd.get("key") or "").strip()
        if not key:
            continue
        sub_type = str(sd.get("valueType") or "numeric").strip().lower()
        sub_raw = extracted_parts.get(key)
        if sub_raw is None or str(sub_raw).strip() == "":
            parsed_sub[key] = None
            if sd.get("required"):
                worst_status = "ambiguous"
                warnings.append(f"missing_subfield:{key}")
            continue

        if sub_type == "numeric":
            sub_cfg = {
                "targetUnit": sd.get("targetUnit") or sd.get("unit") or default_unit,
                "unitConversions": sd.get("unitConversions") or default_conversions,
                "minValue": sd.get("minValue"),
                "maxValue": sd.get("maxValue"),
                "decimals": sd.get("decimals"),
            }
            sub_res = _parse_single_numeric(sub_raw, sub_cfg)
            parsed_sub[key] = sub_res["parsedValue"]
            norm_pieces.append(f"{key}={sub_res['normalizedValue']}")
            if sub_res["status"] == "unit_suspect":
                worst_status = "unit_suspect"
                if sub_res["warning"]:
                    warnings.append(f"{key}:{sub_res['warning']}")
            elif sub_res["status"] == "ambiguous" and worst_status == "ok":
                worst_status = "ambiguous"
                if sub_res["warning"]:
                    warnings.append(f"{key}:{sub_res['warning']}")
        else:
            clean = str(sub_raw).strip()
            parsed_sub[key] = clean
            norm_pieces.append(f"{key}={clean}")

    if not any(v is not None for v in parsed_sub.values()):
        worst_status = "ambiguous"
        warnings.append("composite_parse_empty")

    return {
        "rawValue": raw_val,
        "normalizedValue": " | ".join(norm_pieces) if norm_pieces else str(raw_val or "").strip(),
        "parsedValue": parsed_sub,
        "status": worst_status,
        "warning": "; ".join(warnings) if warnings else None,
    }


def _parse_identifier(raw_val: Any, cfg: dict[str, Any]) -> dict[str, Any]:
    strip_spaces = bool(cfg.get("stripSpaces", True))
    strip_punct = bool(cfg.get("stripPunctuation", False))
    uppercase = bool(cfg.get("uppercase", True))
    regex_pattern = str(cfg.get("regexPattern") or "").strip()

    s = unicodedata.normalize("NFKC", str(raw_val or "")).strip()
    if strip_spaces:
        s = _SPACE_RE.sub("", s)
    else:
        s = _SPACE_RE.sub(" ", s)
    if strip_punct:
        s = _PUNCT_RE.sub("", s)
    if uppercase:
        s = s.upper()

    status = "ok"
    warning: str | None = None
    pattern_valid: bool | None = None
    if regex_pattern:
        try:
            pattern_valid = bool(re.fullmatch(regex_pattern, s))
            if not pattern_valid:
                status = "ambiguous"
                warning = f"identifier_pattern_mismatch (expected {regex_pattern})"
        except re.error as exc:
            warning = f"invalid_regex_pattern:{exc}"

    return {
        "rawValue": raw_val,
        "normalizedValue": s,
        "parsedValue": {
            "code": s,
            "patternValid": pattern_valid,
        },
        "status": status,
        "warning": warning,
    }


def parse_attribute_value(
    attr_def: dict[str, Any],
    raw_value: Any,
    *,
    llm_status: str | None = None,
) -> dict[str, Any]:
    """Deterministically normalize and validate one attribute's extracted value(s)."""
    value_type = str(attr_def.get("valueType") or "text").strip().lower()
    parse_cfg = attr_def.get("parseConfig") if isinstance(attr_def.get("parseConfig"), dict) else {}
    multi = bool(attr_def.get("multiValue"))

    def _is_empty(val: Any) -> bool:
        if val is None:
            return True
        if isinstance(val, str):
            return not val.strip()
        if isinstance(val, (list, dict)):
            return len(val) == 0
        return False

    if _is_empty(raw_value):
        return {
            "rawValue": None,
            "normalizedValue": [] if multi else None,
            "parsedValue": [] if multi else None,
            "status": "missing",
            "warning": None,
        }

    def _parse_one(item: Any) -> dict[str, Any]:
        if value_type == "numeric":
            return _parse_single_numeric(item, parse_cfg)
        if value_type == "composite":
            return _parse_composite(item, parse_cfg)
        if value_type == "identifier":
            return _parse_identifier(item, parse_cfg)
        if value_type == "enum":
            clean = _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", str(item or "")).strip())
            allowed = parse_cfg.get("allowedValues")
            status = "ok"
            warning = None
            if isinstance(allowed, list) and allowed:
                allowed_map = {normalize_alias_key(str(v)): str(v) for v in allowed if str(v).strip()}
                hit = allowed_map.get(normalize_alias_key(clean))
                if hit is not None:
                    clean = hit
                else:
                    status = "ambiguous"
                    warning = "enum_not_in_allowed_values"
            return {
                "rawValue": item,
                "normalizedValue": clean,
                "parsedValue": clean,
                "status": status,
                "warning": warning,
            }
        # Default: text
        clean = _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", str(item or "")).strip())
        return {
            "rawValue": item,
            "normalizedValue": clean,
            "parsedValue": clean,
            "status": "ok" if clean else "missing",
            "warning": None,
        }

    if multi:
        items_list = raw_value if isinstance(raw_value, list) else [raw_value]
        non_empty = [x for x in items_list if not _is_empty(x)]
        if not non_empty:
            return {
                "rawValue": None,
                "normalizedValue": [],
                "parsedValue": [],
                "status": "missing",
                "warning": None,
            }
        sub_results = [_parse_one(x) for x in non_empty]
        statuses = [r["status"] for r in sub_results]
        if "unit_suspect" in statuses:
            merged_status = "unit_suspect"
        elif "ambiguous" in statuses or llm_status == "ambiguous":
            merged_status = "ambiguous"
        else:
            merged_status = "ok"
        warnings = [r["warning"] for r in sub_results if r.get("warning")]
        return {
            "rawValue": non_empty,
            "normalizedValue": [r["normalizedValue"] for r in sub_results],
            "parsedValue": [r["parsedValue"] for r in sub_results],
            "status": merged_status,
            "warning": "; ".join(warnings) if warnings else None,
        }

    single_raw = raw_value[0] if isinstance(raw_value, list) and raw_value else raw_value
    res = _parse_one(single_raw)
    if res["status"] == "ok" and llm_status in ("ambiguous", "unit_suspect"):
        res["status"] = llm_status
    return res
