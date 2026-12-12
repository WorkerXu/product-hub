"""Pure format normalization (R9.1) and deterministic open-value parsers (open_value_rules.json).

Aligned strictly with the official published v3 public files under `docs/attr-vocab/v3/`:
- `normalization_and_rules.json`: R9.1 `punct_map`, `tm_sentinel`, `test_vectors`, and R3.2 `placeholders`.
- `open_value_rules.json`: 10 open attributes (`model_code`, `movement_model`, and 8 A4 hard parameters)
  with their `eval_bucket`, `required_units`, `canonical_unit`, and `validation_regex`.

Key invariants:
1. Handle explicit `™` (`\\u2122`) BEFORE NFKC via private sentinel (default `U+E000`).
2. Execute NFKC, strip `®`, ASCII/Unicode lowercase, and apply exact `punct_map` from
   `normalization_and_rules.json` (including `×` -> `*`).
3. Collapse standalone `tm` bounded by non-[a-z0-9] via the same sentinel to `"tm"` — EXCEPT for
   `model_code`, where space-separated standalone ASCII `TM` segments (e.g. `AB 12 TM 34`) preserve
   segment boundaries per R4.4.
4. Preserve single spaces between ASCII words (`New Wave` != `NewWave`) and preserve `3ATM` / `HTM 100`.
5. Format normalization NEVER performs semantic synonym substitution or hypernym collapse.
6. Open-value parsers use exact `Decimal` arithmetic, preserve multi-axis order, require declared
   units where mandated, and validate against `open_value_rules.json` `validation_regex`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from typing import Any, Iterable, Mapping

NORMALIZATION_VERSION = "R9.1"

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

# Exact R9.1 punct_map from docs/attr-vocab/v3/normalization_and_rules.json
DEFAULT_PUNCT_MAP: dict[str, str] = {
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
    "‘": "'",
    "’": "'",
    "—": "-",
    "–": "-",
    "－": "-",
    "−": "-",
    "•": "·",
    "・": "·",
    "∙": "·",
    "／": "/",
    "＋": "+",
    "＊": "*",
    "×": "*",
}

DEFAULT_TM_SENTINEL = "\uE000"

DEFAULT_R91_TEST_VECTORS: tuple[dict[str, Any], ...] = (
    {"a": "Orbit™Line", "b": "OrbitTMLine", "expected_equal": True},
    {"a": "Orbit™Line", "b": "Orbit ＴＭ Line", "expected_equal": True},
    {"a": "3ATM", "b": "3A", "expected_equal": False},
    {"a": "New Wave", "b": "NewWave", "expected_equal": False},
    {"a": "１８Ｋ玫瑰金", "b": "18k玫瑰金", "expected_equal": True},
)

DEFAULT_RAW_PLACEHOLDERS: tuple[str, ...] = (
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
    "-",
    "—",
    "常规",
    "0",
    "0.00",
)

# Official R9.1 regexes (matching docs/attr-vocab/v3/normalization_and_rules.json & check_alignment.py)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060]")
_EXPLICIT_TM_RE = re.compile(r"\s*™\s*")
_STANDALONE_TM_RE = re.compile(r"(?<![a-z0-9])\s*tm\s*(?![a-z0-9])")
_AROUND_PUNCT_RE = re.compile(r"\s*([,;:.()\[\]\"'\-·/+*])\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_BETWEEN_ZH_EN_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])")
_BETWEEN_ZH_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")

# Open-value parser helpers
_AXIS_SPLIT_RE = re.compile(r"\s*[×\*x]\s*")
_AXIS_SEG_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]*)$")
_SINGLE_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]+)$")

_YEAR_RE = re.compile(r"^((?:19|20)\d{2})年?$")
_SEASON_YEAR_SUFFIX_SWAP_RE = re.compile(r"^(\d{2})(ss|fw)$")
_CHINESE_SINGLE_SEASON_CANON: dict[str, str] = {
    "春": "春季",
    "春季": "春季",
    "夏": "夏季",
    "夏季": "夏季",
    "秋": "秋季",
    "秋季": "秋季",
    "冬": "冬季",
    "冬季": "冬季",
}
_RING_UNIT_SPACE_RE = re.compile(r"(?<=\d)\s+(?=(?:号|码|cm|厘米|mm|毫米|寸|英寸|in)$)")
_RING_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)(号|码|cm|厘米|mm|毫米|寸|英寸|in)?$")

_MODEL_TRAILING_F_RE = re.compile(r"^(.+?)\s+f$")
_MOVEMENT_PREFIX_RE = re.compile(r"^(?:calibre|caliber|cal\.|cal(?=\s)|机芯型号)[\s:.]*")


def parse_unicode_codepoint(spec: str) -> str:
    """Parse a sentinel spec like `'U+E000'` or a single literal character."""
    s = str(spec or "").strip()
    if s.upper().startswith("U+"):
        return chr(int(s[2:], 16))
    if len(s) == 1:
        return s
    raise ValueError(f"Unsupported tm_sentinel specification: {spec!r}")


@dataclass(frozen=True, slots=True)
class NormalizationConfig:
    rule_id: str
    punct_map: dict[str, str]
    punct_table: dict[int, str]
    tm_sentinel: str
    test_vectors: tuple[dict[str, Any], ...]
    placeholders: frozenset[str]


def _build_normalization_config(
    *,
    rule_id: str,
    punct_map: Mapping[str, str],
    tm_sentinel: str,
    test_vectors: Iterable[Mapping[str, Any]],
    raw_placeholders: Iterable[str],
    verify_vectors: bool = True,
) -> NormalizationConfig:
    pm = {str(k): str(v) for k, v in punct_map.items()}
    pt = str.maketrans(pm)
    sentinel_char = parse_unicode_codepoint(tm_sentinel)
    vectors = tuple(dict(tv) for tv in test_vectors)

    # First construct config with temporary empty placeholders so we can normalize raw_placeholders
    tmp_cfg = NormalizationConfig(
        rule_id=str(rule_id),
        punct_map=pm,
        punct_table=pt,
        tm_sentinel=sentinel_char,
        test_vectors=vectors,
        placeholders=frozenset(),
    )
    norm_placeholders = frozenset(
        nk for nk in (normalize_format(p, config=tmp_cfg) for p in raw_placeholders) if nk
    )
    cfg = NormalizationConfig(
        rule_id=tmp_cfg.rule_id,
        punct_map=pm,
        punct_table=pt,
        tm_sentinel=sentinel_char,
        test_vectors=vectors,
        placeholders=norm_placeholders,
    )
    if verify_vectors:
        verify_normalization_test_vectors(cfg)
    return cfg


def verify_normalization_test_vectors(config: NormalizationConfig) -> None:
    """Run all test_vectors declared in `normalization_and_rules.json` against `normalize_format`."""
    failures: list[str] = []
    for idx, tv in enumerate(config.test_vectors):
        a = str(tv.get("a", ""))
        b = str(tv.get("b", ""))
        expected = bool(tv.get("expected_equal"))
        na = normalize_format(a, config=config)
        nb = normalize_format(b, config=config)
        actual = na == nb
        if actual != expected:
            failures.append(
                f"test_vectors[{idx}]: normalize({a!r})={na!r} vs normalize({b!r})={nb!r} "
                f"-> equal={actual}, expected={expected}"
            )
    if failures:
        raise ValueError("Normalization test vector check failed:\n- " + "\n- ".join(failures))


def load_normalization_config(rules_doc: Mapping[str, Any]) -> NormalizationConfig:
    """Build and verify a `NormalizationConfig` from `normalization_and_rules.json`."""
    algo = rules_doc.get("normalization_algorithm")
    if not isinstance(algo, Mapping):
        raise ValueError("normalization_and_rules.json missing 'normalization_algorithm' object.")
    rule_id = str(algo.get("rule_id") or "").strip()
    if not rule_id:
        raise ValueError("normalization_algorithm missing 'rule_id'.")
    punct_map = algo.get("punct_map")
    if not isinstance(punct_map, Mapping) or not punct_map:
        raise ValueError("normalization_algorithm missing non-empty 'punct_map'.")
    tm_sentinel = str(algo.get("tm_sentinel") or "").strip()
    if not tm_sentinel:
        raise ValueError("normalization_algorithm missing 'tm_sentinel'.")
    vectors = algo.get("test_vectors")
    if not isinstance(vectors, list) or not vectors:
        raise ValueError("normalization_algorithm missing non-empty 'test_vectors'.")

    # Extract R3.2 placeholders from rules registry if present
    raw_placeholders: list[str] = list(DEFAULT_RAW_PLACEHOLDERS)
    raw_rules = rules_doc.get("rules")
    if isinstance(raw_rules, list):
        for r in raw_rules:
            if isinstance(r, Mapping) and r.get("rule_id") == "R3.2":
                params = r.get("params")
                if isinstance(params, Mapping) and isinstance(params.get("placeholders"), list):
                    raw_placeholders = [str(x) for x in params["placeholders"]]
                break

    return _build_normalization_config(
        rule_id=rule_id,
        punct_map=punct_map,
        tm_sentinel=tm_sentinel,
        test_vectors=vectors,
        raw_placeholders=raw_placeholders,
        verify_vectors=True,
    )


@dataclass(frozen=True, slots=True)
class OpenValueRule:
    attr_code: str
    eval_bucket: str  # "A4" | "A2/A3"
    categories: tuple[str, ...]
    evidence_policy: str
    rule_refs: tuple[str, ...]
    validation_regex: re.Pattern[str]
    validation_regex_raw: str
    required_units: tuple[str, ...] = ()
    canonical_unit: str | None = None
    canonical_example: str = ""


DEFAULT_OPEN_VALUE_RULES_SPEC: dict[str, dict[str, Any]] = {
    "model_code": {
        "eval_bucket": "A2/A3",
        "categories": ["腕表", "箱包", "首饰/饰品", "服装", "鞋靴", "配饰"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.3", "R4.4", "R9.1"],
        "validation_regex": r"^(?=.*[a-z0-9])[a-z0-9][a-z0-9 ./\-_]*[a-z0-9]$|^[a-z0-9]{2,}$",
        "canonical_example": "126610LN-0001 / AS1160 B04852 94305",
    },
    "movement_model": {
        "eval_bucket": "A2/A3",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R4.5", "R9.2"],
        "validation_regex": r"^[a-z0-9][a-z0-9 ./\-_]*$",
        "canonical_example": "Cal.3235 -> 3235",
    },
    "case_diameter_mm": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["mm", "毫米"],
        "canonical_unit": "mm",
        "validation_regex": r"^\d+(?:\.\d+)?(?:\*\d+(?:\.\d+)?)?\s*(?:mm|毫米)$",
        "canonical_example": "40mm / 32.5*24mm",
    },
    "case_thickness_mm": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["mm", "毫米"],
        "canonical_unit": "mm",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:mm|毫米)$",
        "canonical_example": "11.8mm",
    },
    "water_resistance": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["m", "米", "ATM", "bar"],
        "canonical_unit": "m|atm|bar",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:m|米|atm|bar)$",
        "canonical_example": "30m / 100m / 3atm",
    },
    "power_reserve": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["h", "hr", "hrs", "小时", "日", "天"],
        "canonical_unit": "h|日|天",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:h|hr|hrs|小时|日|天)$",
        "canonical_example": "70h / 3日",
    },
    "dimensions_cm": {
        "eval_bucket": "A4",
        "categories": ["箱包"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2", "R7.3"],
        "required_units": ["cm", "厘米", "mm", "毫米", "寸", "英寸"],
        "validation_regex": r"^\d+(?:\.\d+)?(?:\*\d+(?:\.\d+)?){0,2}\s*(?:cm|厘米|mm|毫米|寸|英寸)$",
        "canonical_example": "25*14*9cm / 26*17cm / 26寸",
    },
    "season_year": {
        "eval_bucket": "A4",
        "categories": ["箱包"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.1", "R7.1", "R7.2"],
        "validation_regex": r"^(?:(?:19|20)\d{2}年?|(?:ss|fw|pf|sc|ar|aw)\d{2}|\d{2}(?:ss|fw|c|p|s))$",
        "canonical_example": "2024 / FW25",
    },
    "season": {
        "eval_bucket": "A4",
        "categories": ["服装"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1"],
        "validation_regex": r"^(?:(?:ss|fw|aw|pf)\d{2}|(?:20)?\d{2}(?:春夏|秋冬|早春|早秋|春|夏|秋|冬)|(?:早春|早秋|春夏|秋冬|[春夏秋冬]季?))$",
        "canonical_example": "FW25 / 冬季",
    },
    "ring_or_size": {
        "eval_bucket": "A4",
        "categories": ["首饰/饰品"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.3", "R7.1"],
        "validation_regex": r"^(?:均码|f|\d+(?:\.\d+)?(?:号|码|cm|厘米|mm|毫米|寸|英寸|in)?)$",
        "canonical_example": "12号 / 45cm / 均码",
    },
}


def load_open_value_rules(open_doc: Mapping[str, Any]) -> dict[str, OpenValueRule]:
    """Load and compile all open-value rules from `open_value_rules.json`."""
    raw_open = open_doc.get("open_attributes")
    if not isinstance(raw_open, Mapping) or not raw_open:
        raise ValueError("open_value_rules.json missing non-empty 'open_attributes' object.")
    out: dict[str, OpenValueRule] = {}
    for attr_code, info in raw_open.items():
        acode = str(attr_code).strip()
        if not acode or not isinstance(info, Mapping):
            raise ValueError(f"Invalid open_attributes entry: {attr_code!r}")
        rx_raw = str(info.get("validation_regex") or "").strip()
        if not rx_raw:
            raise ValueError(f"Open attribute '{acode}' missing 'validation_regex'.")
        try:
            rx_compiled = re.compile(rx_raw)
        except re.error as exc:
            raise ValueError(f"Open attribute '{acode}' has invalid validation_regex {rx_raw!r}: {exc}") from exc
        out[acode] = OpenValueRule(
            attr_code=acode,
            eval_bucket=str(info.get("eval_bucket") or "A4").strip(),
            categories=tuple(str(c).strip() for c in (info.get("categories") or []) if str(c).strip()),
            evidence_policy=str(info.get("evidence_policy") or "text_or_structured_only").strip(),
            rule_refs=tuple(str(r).strip() for r in (info.get("rule_refs") or []) if str(r).strip()),
            validation_regex=rx_compiled,
            validation_regex_raw=rx_raw,
            required_units=tuple(str(u).strip() for u in (info.get("required_units") or []) if str(u).strip()),
            canonical_unit=str(info["canonical_unit"]).strip() if info.get("canonical_unit") else None,
            canonical_example=str(info.get("canonical_example") or "").strip(),
        )
    return out


def _pick_sentinel(text: str, *, preferred: str = DEFAULT_TM_SENTINEL) -> str:
    if preferred and preferred not in text:
        return preferred
    code = ord(preferred) if preferred else 0xE000
    while chr(code) in text:
        code += 1
    return chr(code)


def normalize_format(
    text: str | int | float | None,
    *,
    attr_code: str | None = None,
    preserve_standalone_tm_spaces: bool | None = None,
    config: NormalizationConfig | None = None,
) -> str:
    """Pure R9.1 format normalization aligned with `normalization_and_rules.json`.

    Order of operations:
    1. Strip zero-width characters (`_ZERO_WIDTH_RE`) and outer whitespace.
    2. BEFORE NFKC: replace `\\s*™\\s*` with a padded private sentinel (`U+E000` by default).
    3. Apply NFKC, remove `®`, lowercase, and translate via `punct_map` (including `×` -> `*`).
    4. Unless `preserve_standalone_tm_spaces` is True (default for `model_code`), replace
       standalone word-boundary `tm` (`(?<![a-z0-9])\\s*tm\\s*(?![a-z0-9])`) with the same sentinel.
    5. Collapse `\\s*<sentinel>\\s*` into `"tm"`.
    6. Strip whitespace around punctuation (`_AROUND_PUNCT_RE`) and collapse whitespace to single spaces.
    7. Strip whitespace between CJK (`\\u4e00-\\u9fff`) and ASCII alphanumerics or adjacent CJK,
       preserving single spaces between ASCII words (`New Wave` != `NewWave`).
    """
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""

    cfg = config or DEFAULT_NORMALIZATION_CONFIG

    s = _ZERO_WIDTH_RE.sub("", s).strip()
    if not s:
        return ""

    sentinel = _pick_sentinel(s, preferred=cfg.tm_sentinel)

    # Critical: protect explicit ™ BEFORE NFKC (NFKC turns ™ -> TM)
    s = _EXPLICIT_TM_RE.sub(f" {sentinel} ", s)

    s = unicodedata.normalize("NFKC", s).replace("®", "").lower().translate(cfg.punct_table)

    keep_tm_spaces = (
        (attr_code == "model_code")
        if preserve_standalone_tm_spaces is None
        else bool(preserve_standalone_tm_spaces)
    )
    if not keep_tm_spaces:
        s = _STANDALONE_TM_RE.sub(f" {sentinel} ", s)

    s = re.sub(rf"\s*{re.escape(sentinel)}\s*", "tm", s)
    s = _AROUND_PUNCT_RE.sub(r"\1", s)
    s = _WHITESPACE_RE.sub(" ", s).strip()
    s = _BETWEEN_ZH_EN_RE.sub("", s)
    s = _BETWEEN_ZH_RE.sub("", s)
    return s


# Initialize module-level defaults AFTER `normalize_format` is defined so test_vectors run at import.
DEFAULT_NORMALIZATION_CONFIG: NormalizationConfig = _build_normalization_config(
    rule_id=NORMALIZATION_VERSION,
    punct_map=DEFAULT_PUNCT_MAP,
    tm_sentinel=DEFAULT_TM_SENTINEL,
    test_vectors=DEFAULT_R91_TEST_VECTORS,
    raw_placeholders=DEFAULT_RAW_PLACEHOLDERS,
    verify_vectors=True,
)

DEFAULT_OPEN_VALUE_RULES: dict[str, OpenValueRule] = load_open_value_rules(
    {"open_attributes": DEFAULT_OPEN_VALUE_RULES_SPEC}
)


def detect_status_sentinel(
    value: object,
    *,
    config: NormalizationConfig | None = None,
) -> str | None:
    """Return `'MISSING'`, `'FAILED'`, or `None` for non-sentinel values."""
    if value is None:
        return "MISSING"
    if isinstance(value, list):
        return "MISSING" if len(value) == 0 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    if not isinstance(value, str):
        return None
    norm = normalize_format(value, config=config)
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


def _parse_multi_axis_measure(
    norm: str,
    *,
    allowed_units: Mapping[str, str],
    max_axes: int,
) -> str | None:
    """Parse 1..max_axes ordered numeric measurements requiring explicit valid units."""
    if not norm:
        return None
    parts = _AXIS_SPLIT_RE.split(norm)
    if not (1 <= len(parts) <= max_axes):
        return None

    nums: list[str] = []
    units: list[str | None] = []
    for part in parts:
        seg = part.strip()
        m = _AXIS_SEG_RE.match(seg)
        if not m:
            return None
        num_str = canonical_decimal_str(m.group(1))
        if num_str is None:
            return None
        raw_u = m.group(2)
        if raw_u:
            norm_u = allowed_units.get(raw_u)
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
    norm_config: NormalizationConfig | None = None,
    open_rules: Mapping[str, OpenValueRule] | None = None,
) -> OpenValueParseResult:
    """Deterministically parse open-value attributes per `open_value_rules.json`.

    Supports all 10 open attributes (8 A4 hard parameters + `model_code` + `movement_model`).
    Validates against the rule's `validation_regex`, enforces required units and positive decimals,
    and returns a deterministic canonical value and canonical key (`open:<attr>:<canonical>`).
    """
    cfg = norm_config or DEFAULT_NORMALIZATION_CONFIG
    rules_map = open_rules if open_rules is not None else DEFAULT_OPEN_VALUE_RULES
    rule = rules_map.get(attr_code)
    if rule is None:
        return OpenValueParseResult(ok=False, reason=f"unsupported_open_value_attr:{attr_code}")

    prefix = f"open:{attr_code}:" if key_prefix is None else key_prefix
    norm = normalize_format(raw_value, attr_code=attr_code, config=cfg)
    if not norm or norm in cfg.placeholders:
        return OpenValueParseResult(ok=False, reason="invalid_or_placeholder_open_value")

    parsed: str | None = None

    if attr_code == "case_diameter_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=2,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_case_diameter_format_or_unit")

    elif attr_code == "case_thickness_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=1,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_case_thickness_format_or_unit")

    elif attr_code == "water_resistance":
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        unit = {"m": "m", "米": "m", "atm": "atm", "bar": "bar"}.get(m.group(2))
        if num_str is None or unit is None:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        parsed = f"{num_str}{unit}"

    elif attr_code == "power_reserve":
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        # Per open_value_rules.json: hr/hrs/小时 -> h; preserve 日 / 天 granularity
        unit = {
            "h": "h",
            "hr": "h",
            "hrs": "h",
            "小时": "h",
            "日": "日",
            "天": "天",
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
                "英寸": "英寸",
            },
            max_axes=3,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_dimensions_format_or_missing_unit")

    elif attr_code == "season_year":
        compact = norm.replace(" ", "")
        if not rule.validation_regex.fullmatch(compact):
            return OpenValueParseResult(ok=False, reason="invalid_season_year_format")
        m_y = _YEAR_RE.match(compact)
        if m_y:
            parsed = m_y.group(1)
        else:
            m_sw = _SEASON_YEAR_SUFFIX_SWAP_RE.match(compact)
            if m_sw:
                parsed = f"{m_sw.group(2)}{m_sw.group(1)}"
            else:
                parsed = compact

    elif attr_code == "season":
        compact = norm.replace(" ", "")
        if not rule.validation_regex.fullmatch(compact):
            return OpenValueParseResult(ok=False, reason="invalid_season_format")
        parsed = _CHINESE_SINGLE_SEASON_CANON.get(compact, compact)

    elif attr_code == "ring_or_size":
        cand = _RING_UNIT_SPACE_RE.sub("", norm)
        if not rule.validation_regex.fullmatch(cand):
            return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
        if cand in ("均码", "f"):
            parsed = "均码"
        else:
            m_rm = _RING_MEASURE_RE.match(cand)
            if not m_rm:
                return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
            num_str = canonical_decimal_str(m_rm.group(1))
            if num_str is None:
                return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
            raw_u = m_rm.group(2) or ""
            if raw_u in ("", "号", "码"):
                parsed = f"{num_str}号"
            else:
                len_map = {
                    "cm": "cm",
                    "厘米": "cm",
                    "mm": "mm",
                    "毫米": "mm",
                    "寸": "寸",
                    "英寸": "in",
                    "in": "in",
                }
                mapped_u = len_map.get(raw_u)
                if mapped_u is None:
                    return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
                parsed = f"{num_str}{mapped_u}"

    elif attr_code == "model_code":
        # Strip trailing isolated platform placeholder " F" (R3.3 / R4.4)
        cleaned = norm
        m_f = _MODEL_TRAILING_F_RE.match(cleaned)
        if m_f:
            cleaned = m_f.group(1).strip()
        if not cleaned or cleaned in cfg.placeholders:
            return OpenValueParseResult(ok=False, reason="invalid_model_code")
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_model_code")
        if not rule.validation_regex.fullmatch(cleaned):
            return OpenValueParseResult(ok=False, reason="invalid_model_code")
        parsed = cleaned

    elif attr_code == "movement_model":
        cleaned = _MOVEMENT_PREFIX_RE.sub("", norm).strip()
        if not cleaned or cleaned in cfg.placeholders:
            return OpenValueParseResult(ok=False, reason="invalid_movement_model")
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_movement_model")
        if not rule.validation_regex.fullmatch(cleaned):
            return OpenValueParseResult(ok=False, reason="invalid_movement_model")
        parsed = cleaned

    else:
        # Generic fallback for any future open attribute declared in open_value_rules.json
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason=f"invalid_open_value:{attr_code}")
        parsed = norm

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
    config: NormalizationConfig | None = None,
) -> str | None:
    """Public rule helper for cleaning raw source `series_name` fields (R6.1–R6.3).

    Note: This is an extraction/annotation source-cleaning rule, NOT an automatic synonym
    expander for scoring predictions.
    """
    cfg = config or DEFAULT_NORMALIZATION_CONFIG
    text = str(raw_series or "").strip()
    if not text:
        return None
    text = unicodedata.normalize("NFKC", text).strip()
    for suffix in ("-废弃", "-重复"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    if not text:
        return None

    cat_norms = {normalize_format(c, config=cfg) for c in category_terms if normalize_format(c, config=cfg)}
    protected_norms = {
        normalize_format(p, config=cfg) for p in protected_series_names if normalize_format(p, config=cfg)
    }

    # Check "品类/系列名" slash prefix
    if "/" in text:
        left, right = text.split("/", 1)
        if normalize_format(left, config=cfg) in cat_norms and right.strip():
            text = right.strip()

    # Preserve protected inherent series names verbatim before brand-prefix stripping
    if normalize_format(text, config=cfg) in protected_norms:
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
            continue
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
    for c in sorted(
        {unicodedata.normalize("NFKC", str(x)).strip() for x in category_terms if str(x).strip()},
        key=len,
        reverse=True,
    ):
        if len(text) > len(c) and text.endswith(c):
            rem = text[: -len(c)].strip()
            if rem and normalize_format(rem, config=cfg) not in cat_norms:
                text = rem
                break
    if text.endswith("系列") and len(text) > 2:
        text = text[:-2].strip()

    norm_final = normalize_format(text, config=cfg)
    if not norm_final or norm_final in cfg.placeholders or norm_final in cat_norms:
        return None
    return text
