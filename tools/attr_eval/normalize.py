"""Pure format normalization and deterministic open-value parsers for attr-eval v3.

Strict rules (docs/attr-spec-conventions.md & docs/design/attr-m0-redesign-review.md):
1. Handle explicit `™` (`\\u2122`) BEFORE NFKC so `™` is distinguished from bare ASCII `TM`.
2. After NFKC & ASCII lowercasing, collapse standalone `tm` bounded on both sides by non-[a-z0-9]
   together with adjacent whitespace into the same `tm` token — EXCEPT for `model_code`, where
   space-separated standalone `TM` segments (e.g. `AB 12 TM 34`) MUST NOT be swallowed.
3. Preserve single spaces between ASCII words (`New Wave` != `NewWave`) and preserve `3ATM` / `HTM 100`.
4. Format normalization NEVER performs semantic synonym substitution or hypernym collapse.
5. Open-value parsers (8 A4 hard parameters + `model_code` + `movement_model`) use exact `Decimal`
   arithmetic, preserve multi-axis order, require declared units, and reject bare numbers where
   units are mandatory.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from typing import Iterable

NORMALIZATION_VERSION = "norm-v3"

HARD_PARAM_ATTRS: tuple[str, ...] = (
    "case_diameter_mm",
    "case_thickness_mm",
    "water_resistance",
    "power_reserve",
    "dimensions_cm",
    "season_year",
    "season",
    "ring_or_size",
)

OPEN_IDENTIFIER_ATTRS: tuple[str, ...] = (
    "model_code",
    "movement_model",
)

ALL_OPEN_VALUE_ATTRS: tuple[str, ...] = HARD_PARAM_ATTRS + OPEN_IDENTIFIER_ATTRS

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\u034f\u180e]")
_EXPLICIT_TM_RE = re.compile(r"[\s\u3000\u00a0]*\u2122[\s\u3000\u00a0]*")
_STANDALONE_ASCII_TM_RE = re.compile(r"\s*(?<![a-z0-9])tm(?![a-z0-9])\s*")
_WHITESPACE_RE = re.compile(r"\s+")

_CJK_CLASS = r"\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af"
_CJK_SPACE_RE = re.compile(rf"(?<=[{_CJK_CLASS}])\s+|\s+(?=[{_CJK_CLASS}])")
_PUNCT_SPACE_RE = re.compile(r"\s*([,;:.()\[\]\"'/+\*\-·×])\s*")

_PUNCT_TRANSLATION = str.maketrans(
    {
        "，": ",",
        "、": ",",
        "；": ";",
        "：": ":",
        "。": ".",
        "（": "(",
        "）": ")",
        "【": "[",
        "】": "]",
        "“": '"',
        "”": '"',
        "「": '"',
        "」": '"',
        "『": '"',
        "』": '"',
        "‘": "'",
        "’": "'",
        "—": "-",
        "–": "-",
        "－": "-",
        "―": "-",
        "‐": "-",
        "‑": "-",
        "‒": "-",
        "−": "-",
        "•": "·",
        "・": "·",
        "･": "·",
        "∙": "·",
        "／": "/",
        "＋": "+",
        "＊": "*",
    }
)

_INVALID_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "未知",
        "未知系列",
        "通用系列",
        "其他",
        "其他材质",
        "其他款式",
        "暂无",
        "暂无名称",
        "字段待删",
        "default",
        "默认尺寸",
        "待定",
        "null",
        "none",
        "n/a",
        "na",
        "-",
        "常规",
    }
)

_AXIS_LABEL_PREFIX_RE = re.compile(r"^(?:底长|底宽|上宽|下宽|表径|直径|长|宽|高|厚|深)[:：]?")
_AXIS_SPLIT_RE = re.compile(r"\s*[×\*x]\s*")
_AXIS_SEG_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]*)$")
_SINGLE_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]+)$")

_YEAR_RE = re.compile(r"^(\d{4})年?$")
_SEASON_CODE_PREFIX_RE = re.compile(r"^(ss|fw|aw|pf|ps|cr)(\d{2}|\d{4})$")
_SEASON_CODE_SUFFIX_RE = re.compile(r"^(\d{2}|\d{4})(ss|fw|aw|pf|ps|cr)$")

_CHINESE_SEASON_MAP: dict[str, str] = {
    "春": "春",
    "春季": "春",
    "夏": "夏",
    "夏季": "夏",
    "秋": "秋",
    "秋季": "秋",
    "冬": "冬",
    "冬季": "冬",
    "春夏": "春夏",
    "春夏季": "春夏",
    "秋冬": "秋冬",
    "秋冬季": "秋冬",
    "春秋": "春秋",
    "春秋季": "春秋",
    "四季": "四季",
}

_RING_NUM_RE = re.compile(r"^(?:#|圈号[:：]?|指圈[:：]?|戒圈[:：]?)?(\d+(?:\.\d+)?)(?:号|码)?$")
_RING_LETTER_RE = re.compile(r"^(xxs|xs|s|m|l|xl|xxl)(?:号|码)?$")
_RING_LEN_SINGLE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米|in|inch|inches|英寸)$")
_RING_LEN_RANGE_RE = re.compile(
    r"^(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米|in|inch|inches|英寸)?\s*([-\+])\s*"
    r"(\d+(?:\.\d+)?)\s*(cm|厘米|mm|毫米|in|inch|inches|英寸)$"
)

_MODEL_TRAILING_F_RE = re.compile(r"^(.+?)\s+f$")
_MOVEMENT_PREFIX_RE = re.compile(r"^(?:calibre|caliber|cal\.|cal(?=\s)|机芯型号|机芯编号)[\s:：.]*")


def _pick_sentinel(text: str) -> str:
    code = 0xE000
    while chr(code) in text:
        code += 1
    return chr(code)


def normalize_format(
    text: str | int | float | None,
    *,
    attr_code: str | None = None,
    preserve_standalone_tm_spaces: bool | None = None,
) -> str:
    """Pure format normalization that never changes semantic meaning.

    Order of operations:
    1. Strip zero-width / invisible characters.
    2. BEFORE NFKC: replace `\\s*™\\s*` with a transient sentinel so explicit trademark symbols
       are never conflated with arbitrary ASCII `TM` after NFKC.
    3. Apply NFKC and lowercase.
    4. Unify Chinese/English punctuation and collapse consecutive whitespace.
    5. Unless `preserve_standalone_tm_spaces` is True (default for `model_code`), collapse
       standalone `tm` bounded by non-[a-z0-9] with its adjacent whitespace into the same sentinel.
    6. Strip whitespace around punctuation and adjacent to CJK characters, while preserving single
       spaces between ASCII words (`New Wave` != `NewWave`).
    7. Restore the trademark sentinel to `"tm"`.
    """
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""

    s = _ZERO_WIDTH_RE.sub("", s)
    sentinel = _pick_sentinel(s)

    # Critical: handle explicit ™ BEFORE NFKC (NFKC converts ™ -> TM!)
    s = _EXPLICIT_TM_RE.sub(sentinel, s)

    s = unicodedata.normalize("NFKC", s)
    s = s.lower()
    s = s.translate(_PUNCT_TRANSLATION)
    s = _WHITESPACE_RE.sub(" ", s).strip()

    keep_tm_spaces = (
        (attr_code == "model_code")
        if preserve_standalone_tm_spaces is None
        else bool(preserve_standalone_tm_spaces)
    )
    if not keep_tm_spaces:
        s = _STANDALONE_ASCII_TM_RE.sub(sentinel, s)

    s = _PUNCT_SPACE_RE.sub(r"\1", s)
    s = _CJK_SPACE_RE.sub("", s)
    s = s.replace(sentinel, "tm")
    s = _WHITESPACE_RE.sub(" ", s).strip()
    return s


def detect_status_sentinel(value: object) -> str | None:
    """Return `'MISSING'`, `'FAILED'`, or `None` for non-sentinel values."""
    if value is None:
        return "MISSING"
    if isinstance(value, list):
        return "MISSING" if len(value) == 0 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    if not isinstance(value, str):
        return None
    norm = normalize_format(value)
    if not norm or norm == "missing":
        return "MISSING"
    if norm == "failed":
        return "FAILED"
    return None


def canonical_decimal_str(raw: str) -> str | None:
    """Parse a strictly positive finite decimal and strip redundant trailing zeros."""
    try:
        d = Decimal(raw)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0:
        return None
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _normalize_length_unit(unit: str, allowed: dict[str, str]) -> str | None:
    return allowed.get(unit)


def _parse_multi_axis_measure(
    norm: str,
    *,
    allowed_units: dict[str, str],
    max_axes: int,
) -> str | None:
    """Parse 1..max_axes ordered numeric measurements requiring explicit valid units."""
    if not norm:
        return None
    # Strip trailing parentheses noise? No — reject garbage rather than guessing.
    parts = _AXIS_SPLIT_RE.split(norm)
    if not (1 <= len(parts) <= max_axes):
        return None

    nums: list[str] = []
    units: list[str | None] = []
    for part in parts:
        seg = _AXIS_LABEL_PREFIX_RE.sub("", part.strip())
        m = _AXIS_SEG_RE.match(seg)
        if not m:
            return None
        num_str = canonical_decimal_str(m.group(1))
        if num_str is None:
            return None
        raw_u = m.group(2)
        if raw_u:
            norm_u = _normalize_length_unit(raw_u, allowed_units)
            if norm_u is None:
                return None
            units.append(norm_u)
        else:
            units.append(None)
        nums.append(num_str)

    # Final axis MUST carry a valid unit (bare numbers rejected!)
    final_unit = units[-1]
    if final_unit is None:
        return None

    # Any earlier axis carrying a unit must agree with final_unit
    non_null_units = {u for u in units if u is not None}
    if len(non_null_units) > 1:
        return None

    return "*".join(nums) + final_unit


@dataclass(frozen=True, slots=True)
class OpenValueParseResult:
    ok: bool
    canonical_value: str | None = None
    canonical_key: str | None = None
    reason: str | None = None


def parse_open_value(
    attr_code: str,
    raw_value: str | int | float,
    *,
    key_prefix: str | None = None,
) -> OpenValueParseResult:
    """Deterministically parse open-value attributes into a canonical key.

    Supports the 8 A4 hard parameters plus `model_code` and `movement_model`.
    Returns `ok=False` with a diagnostic reason when syntax or required unit checks fail.
    """
    prefix = f"open:{attr_code}:" if key_prefix is None else key_prefix
    norm = normalize_format(raw_value, attr_code=attr_code)
    if not norm or norm in _INVALID_PLACEHOLDERS:
        return OpenValueParseResult(ok=False, reason="invalid_or_placeholder_open_value")

    parsed: str | None = None

    if attr_code == "case_diameter_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=2,
        )
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_case_diameter_format_or_unit")

    elif attr_code == "case_thickness_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=1,
        )
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_case_thickness_format_or_unit")

    elif attr_code == "water_resistance":
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        unit = {"m": "m", "米": "m", "atm": "atm", "bar": "bar"}.get(m.group(2))
        if num_str is None or unit is None:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        parsed = f"{num_str}{unit}"

    elif attr_code == "power_reserve":
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        unit = {
            "h": "h",
            "hr": "h",
            "hrs": "h",
            "hour": "h",
            "hours": "h",
            "小时": "h",
            "日": "d",
            "天": "d",
        }.get(m.group(2))
        if num_str is None or unit is None:
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        parsed = f"{num_str}{unit}"

    elif attr_code == "dimensions_cm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={
                "cm": "cm",
                "厘米": "cm",
                "mm": "mm",
                "毫米": "mm",
                "寸": "寸",
                "英寸": "in",
                "in": "in",
                "inch": "in",
                "inches": "in",
            },
            max_axes=3,
        )
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_dimensions_format_or_missing_unit")

    elif attr_code == "season_year":
        m_y = _YEAR_RE.match(norm)
        if m_y:
            yr = int(m_y.group(1))
            if 1900 <= yr <= 2099:
                parsed = str(yr)
        else:
            compact = norm.replace(" ", "")
            m_sp = _SEASON_CODE_PREFIX_RE.match(compact)
            m_ss = _SEASON_CODE_SUFFIX_RE.match(compact)
            if m_sp:
                code, yr_raw = m_sp.group(1), m_sp.group(2)
                parsed = f"{code}{yr_raw[-2:]}"
            elif m_ss:
                yr_raw, code = m_ss.group(1), m_ss.group(2)
                parsed = f"{code}{yr_raw[-2:]}"
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_season_year_format")

    elif attr_code == "season":
        compact = norm.replace(" ", "")
        if compact in _CHINESE_SEASON_MAP:
            parsed = _CHINESE_SEASON_MAP[compact]
        else:
            m_sp = _SEASON_CODE_PREFIX_RE.match(compact)
            m_ss = _SEASON_CODE_SUFFIX_RE.match(compact)
            if m_sp:
                parsed = f"{m_sp.group(1)}{m_sp.group(2)[-2:]}"
            elif m_ss:
                parsed = f"{m_ss.group(2)}{m_ss.group(1)[-2:]}"
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_season_format")

    elif attr_code == "ring_or_size":
        compact = norm.replace(" ", "")
        if compact in ("均码", "f"):
            parsed = "free"
        else:
            len_units = {
                "cm": "cm",
                "厘米": "cm",
                "mm": "mm",
                "毫米": "mm",
                "in": "in",
                "inch": "in",
                "inches": "in",
                "英寸": "in",
            }
            m_len = _RING_LEN_SINGLE_RE.match(norm)
            m_rng = _RING_LEN_RANGE_RE.match(norm)
            m_num = _RING_NUM_RE.match(compact)
            m_let = _RING_LETTER_RE.match(compact)
            if m_len:
                num_str = canonical_decimal_str(m_len.group(1))
                u = len_units.get(m_len.group(2))
                if num_str and u:
                    parsed = f"len:{num_str}{u}"
            elif m_rng:
                n1 = canonical_decimal_str(m_rng.group(1))
                u1 = len_units.get(m_rng.group(2)) if m_rng.group(2) else None
                sep = m_rng.group(3)
                n2 = canonical_decimal_str(m_rng.group(4))
                u2 = len_units.get(m_rng.group(5))
                if n1 and n2 and u2 and (u1 is None or u1 == u2):
                    parsed = f"len:{n1}{sep}{n2}{u2}"
            elif m_num:
                num_str = canonical_decimal_str(m_num.group(1))
                if num_str:
                    parsed = f"ring:{num_str}"
            elif m_let:
                parsed = f"size:{m_let.group(1)}"
        if parsed is None:
            return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")

    elif attr_code == "model_code":
        # Strip trailing isolated platform placeholder " F" (conventions Section 3.3)
        cleaned = norm
        m_f = _MODEL_TRAILING_F_RE.match(cleaned)
        if m_f:
            cleaned = m_f.group(1).strip()
        if not cleaned or cleaned in _INVALID_PLACEHOLDERS:
            return OpenValueParseResult(ok=False, reason="invalid_model_code")
        # Reject pure zero placeholder like "0" or "0.00"
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_model_code")
        parsed = cleaned

    elif attr_code == "movement_model":
        cleaned = _MOVEMENT_PREFIX_RE.sub("", norm).strip()
        if not cleaned or cleaned in _INVALID_PLACEHOLDERS:
            return OpenValueParseResult(ok=False, reason="invalid_movement_model")
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_movement_model")
        parsed = cleaned

    else:
        return OpenValueParseResult(ok=False, reason=f"unsupported_open_value_attr:{attr_code}")

    return OpenValueParseResult(
        ok=True,
        canonical_value=parsed,
        canonical_key=f"{prefix}{parsed}",
    )


def clean_series_source_value(
    raw_series: str,
    *,
    own_brand_names: Iterable[str] = (),
    category_terms: Iterable[str] = (),
    protected_series_names: Iterable[str] = (),
) -> str | None:
    """Public rule helper for cleaning raw source `series_name` fields (conventions Section 6 + redesign Section 2).

    Note: This is an extraction/annotation source-cleaning rule, NOT an automatic synonym
    expander for scoring predictions.
    Rules applied in order:
    1. Strip trailing `"-废弃"` marker.
    2. Strip `"品类/系列名"` prefix when the left side is a category/style word.
    3. Strip redundant leading own-brand name/alias ONCE (bounded by space/separator or CJK
       boundary; NEVER strips mid-word coincident letters, other brands, or protected inherent
       series names).
    4. Strip trailing `"系列"` and category/style noun suffixes.
    5. Return `None` if nothing remains or only a placeholder/pure category term remains.
    """
    text = str(raw_series or "").strip()
    if not text:
        return None
    text = unicodedata.normalize("NFKC", text).strip()
    if text.endswith("-废弃"):
        text = text[:-3].strip()
    if not text:
        return None

    cat_norms = {normalize_format(c) for c in category_terms if normalize_format(c)}
    protected_norms = {normalize_format(p) for p in protected_series_names if normalize_format(p)}

    # Check "品类/系列名" slash prefix
    if "/" in text:
        left, right = text.split("/", 1)
        if normalize_format(left) in cat_norms and right.strip():
            text = right.strip()

    # Preserve protected inherent series names verbatim before brand-prefix stripping
    if normalize_format(text) in protected_norms:
        return text

    # Strip leading own-brand name/alias at most ONCE when clearly separated
    brand_candidates = sorted(
        {unicodedata.normalize("NFKC", str(b)).strip() for b in own_brand_names if str(b).strip()},
        key=len,
        reverse=True,
    )
    text_low = text.lower()
    for b in brand_candidates:
        b_low = b.lower()
        if not text_low.startswith(b_low):
            continue
        rest = text[len(b) :]
        if not rest:
            # Entire string is just the brand name (unless protected, already returned above)
            continue
        # Ensure we do not slice inside an ASCII word (e.g., brand "Star" must not slice "Starlight")
        last_b = b_low[-1]
        first_r = rest[0].lower()
        if last_b.isascii() and last_b.isalnum() and first_r.isascii() and first_r.isalnum():
            continue
        candidate = rest.lstrip(" -_/·:：")
        if candidate:
            text = candidate
            break

    # Strip trailing "系列" and pure category/style suffixes
    if text.endswith("系列") and len(text) > 2:
        text = text[:-2].strip()
    for c in sorted({unicodedata.normalize("NFKC", str(x)).strip() for x in category_terms if str(x).strip()}, key=len, reverse=True):
        if len(text) > len(c) and text.endswith(c):
            rem = text[: -len(c)].strip()
            if rem and normalize_format(rem) not in cat_norms:
                text = rem
                break
    if text.endswith("系列") and len(text) > 2:
        text = text[:-2].strip()

    norm_final = normalize_format(text)
    if not norm_final or norm_final in _INVALID_PLACEHOLDERS or norm_final in cat_norms:
        return None
    return text
