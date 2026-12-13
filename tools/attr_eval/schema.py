"""Strict v3 schemas & loaders aligned with `docs/attr-vocab/v3/truth_schema_v3.json`.

Pure Python standard library validation (zero external dependencies like `jsonschema`).

Key invariants:
- Gold records MUST strictly conform to `truth_schema_v3.json`:
  * `schema_version == "3.0.0"`, `record_id` matching `^rec_[0-9a-f]{8,}$`,
    `dataset_name` in the 4 official datasets, boolean `is_hard_negative`,
    `category` as a `concept_slot`, and `attributes` mapping to `concept_slot`,
    `multi_concept_slot`, or `open_value_slot`.
  * `additionalProperties: false` enforced on record root, all 3 slot types,
    `text_evidence`, and `image_evidence`.
  * All legacy v1/v2 fields (`gold_value`, `acceptable_values`, `acceptable_categories`,
    `item_synonyms`, `synonyms`, `hit_count`) and legacy pre-release synthetic gold fields
    (`attr-gold-v3`, `role`, `category_concept_id`, `evidence_type`, `evidences`,
    `status="value"`, `status="unverifiable"`) are REJECTED immediately with `SchemaValidationError`.
- Multi-value attribute values and groups (`functions`) are paired BEFORE any sorting or deduping.
- Duplicate `record_id` in gold or predictions raises `SchemaValidationError`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
from typing import Any

from tools.attr_eval.lexicon import ConceptLexicon
from tools.attr_eval.normalize import (
    ALL_OPEN_VALUE_ATTRS,
    detect_status_sentinel,
    parse_open_value,
)

# Frozen spec Section 1.2 / R2.2 category -> non-category attributes
CATEGORY_ATTRIBUTES: dict[str, tuple[str, ...]] = {
    "腕表": (
        "brand",
        "series",
        "model_code",
        "sex",
        "movement_type",
        "movement_model",
        "case_diameter_mm",
        "case_thickness_mm",
        "case_material",
        "bezel_material",
        "crystal_material",
        "dial_color",
        "dial_shape",
        "strap_material",
        "buckle_type",
        "water_resistance",
        "power_reserve",
        "functions",
    ),
    "箱包": (
        "brand",
        "series",
        "model_code",
        "color",
        "material",
        "bag_style",
        "size_class",
        "dimensions_cm",
        "hardware_color",
        "season_year",
    ),
    "首饰/饰品": (
        "brand",
        "series",
        "model_code",
        "color",
        "material",
        "jewelry_style",
        "metal",
        "gemstone",
        "ring_or_size",
    ),
    "服装": (
        "brand",
        "series",
        "model_code",
        "color",
        "material",
        "apparel_style",
        "sex",
        "season",
    ),
    "鞋靴": (
        "brand",
        "series",
        "model_code",
        "color",
        "material",
        "shoe_style",
        "sex",
    ),
    "配饰": (
        "brand",
        "series",
        "model_code",
        "color",
        "material",
        "accessory_style",
    ),
}

# Frozen spec Section 1.2 / R2.2 vision-allowed whitelist per category
VISION_ALLOWED_ATTRIBUTES: dict[str, frozenset[str]] = {
    "腕表": frozenset({"dial_color", "dial_shape", "strap_material"}),
    "箱包": frozenset({"bag_style", "color", "hardware_color"}),
    "首饰/饰品": frozenset({"jewelry_style", "color", "gemstone"}),
    "服装": frozenset({"apparel_style", "color"}),
    "鞋靴": frozenset({"shoe_style", "color"}),
    "配饰": frozenset({"accessory_style", "color"}),
}

# Official truth_schema_v3.json constraints
TRUTH_SCHEMA_VERSION = "3.0.0"
RECORD_ID_RE = re.compile(r"^rec_[0-9a-f]{8,}$")
JSON_POINTER_RE = re.compile(r"^/")
IMAGE_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

VALID_DATASET_NAMES: frozenset[str] = frozenset(
    {
        "xbiao_watch_products",
        "std_sku_products",
        "lxa_market_products",
        "ahs_unmapped_sku_products",
    }
)

VALID_TRUTH_SLOT_STATUSES: frozenset[str] = frozenset({"ok", "MISSING", "无法判定"})
VALID_TEXT_SOURCE_TYPES: frozenset[str] = frozenset({"text", "structured"})
VALID_IMAGE_PARTS: frozenset[str] = frozenset(
    {
        "overall",
        "dial",
        "case",
        "bezel",
        "strap",
        "bag_body",
        "hardware",
        "jewelry_body",
        "stone_setting",
        "garment",
        "shoe",
        "accessory_body",
    }
)

# Official truth_schema_v3.json attribute -> allowed image_evidence.part constraints
CATEGORY_COLOR_IMAGE_PARTS: dict[str, frozenset[str]] = {
    "箱包": frozenset({"bag_body"}),
    "首饰/饰品": frozenset({"jewelry_body"}),
    "服装": frozenset({"garment"}),
    "鞋靴": frozenset({"shoe"}),
    "配饰": frozenset({"accessory_body"}),
}

COLOR_BODY_IMAGE_PARTS: frozenset[str] = frozenset(
    {"bag_body", "jewelry_body", "garment", "shoe", "accessory_body"}
)

ATTRIBUTE_ALLOWED_IMAGE_PARTS: dict[str, frozenset[str]] = {
    "category": frozenset({"overall"}),
    "hardware_color": frozenset({"hardware"}),
    "color": COLOR_BODY_IMAGE_PARTS,
    "dial_color": frozenset({"dial"}),
    "dial_shape": frozenset({"dial"}),
    "strap_material": frozenset({"strap"}),
    "bag_style": frozenset({"bag_body"}),
    "shoe_style": frozenset({"shoe"}),
    "apparel_style": frozenset({"garment"}),
    "jewelry_style": frozenset({"jewelry_body"}),
    "gemstone": frozenset({"jewelry_body"}),
    "accessory_style": frozenset({"accessory_body"}),
}

_FALLBACK_CATEGORY_ID_TO_LABEL: dict[str, str] = {
    "cat_watch": "腕表",
    "cat_bag": "箱包",
    "cat_jewelry": "首饰/饰品",
    "cat_apparel": "服装",
    "cat_shoes": "鞋靴",
    "cat_accessory": "配饰",
    "cat_non_target": "非主品类",
    "cat:watch": "腕表",
    "cat:bag": "箱包",
    "cat:jewelry": "首饰/饰品",
    "cat:apparel": "服装",
    "cat:shoes": "鞋靴",
    "cat:accessory": "配饰",
    "cat:non_target": "非主品类",
}

_REQUIRED_ROOT_KEYS: frozenset[str] = frozenset(
    {"schema_version", "record_id", "dataset_name", "is_hard_negative", "category", "attributes"}
)
_ALLOWED_ROOT_KEYS: frozenset[str] = _REQUIRED_ROOT_KEYS | frozenset({"hard_negative_stratum", "annotation_meta"})

_REQUIRED_SLOT_KEYS: frozenset[str] = frozenset({"status", "text_evidences", "image_evidences"})
_COMMON_SLOT_KEYS: frozenset[str] = _REQUIRED_SLOT_KEYS | frozenset({"rule_refs", "missing_reason"})
_CONCEPT_SLOT_KEYS: frozenset[str] = _COMMON_SLOT_KEYS | frozenset({"concept_id"})
_MULTI_CONCEPT_SLOT_KEYS: frozenset[str] = _COMMON_SLOT_KEYS | frozenset({"concept_ids"})
_OPEN_VALUE_SLOT_KEYS: frozenset[str] = _COMMON_SLOT_KEYS | frozenset({"raw_value", "canonical_value", "open_rule_id"})

_REQUIRED_TEXT_EV_KEYS: frozenset[str] = frozenset(
    {"source_type", "json_pointer", "verbatim_fragment", "occurrence_index"}
)
_ALLOWED_TEXT_EV_KEYS: frozenset[str] = _REQUIRED_TEXT_EV_KEYS | frozenset({"part", "span_codepoints"})

_REQUIRED_IMAGE_EV_KEYS: frozenset[str] = frozenset({"image_index", "image_sha256", "part"})
_ALLOWED_IMAGE_EV_KEYS: frozenset[str] = _REQUIRED_IMAGE_EV_KEYS | frozenset({"bbox_norm", "is_disputed_visual"})

FORBIDDEN_LEGACY_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "acceptable_categories",
        "item_synonyms",
        "synonyms",
        "gold_category_str",
        "acceptable_values",
        "gold_value",
        "gold_values",
        "hit_count",
        "role",
        "stratum",
        "category_concept_id",
        "lexicon_version",
    }
)

FORBIDDEN_LEGACY_SLOT_KEYS: frozenset[str] = frozenset(
    {
        "gold_value",
        "gold_values",
        "acceptable_values",
        "acceptable_categories",
        "item_synonyms",
        "synonyms",
        "hit_count",
        "evidence_type",
        "evidences",
    }
)

VALID_GOLD_ROLES: frozenset[str] = frozenset({"positive", "hard_negative"})
VALID_GOLD_STATUSES: frozenset[str] = frozenset({"value", "MISSING", "unverifiable"})
VALID_EVIDENCE_TYPES: frozenset[str] = frozenset({"text", "structured", "visual", "none"})


class SchemaValidationError(ValueError):
    """Raised when gold, prediction, ledger, or fault manifest data violates v3 contracts."""


@dataclass(frozen=True, slots=True)
class GoldSlot:
    status: str  # internal normalized: "value" | "MISSING" | "unverifiable"
    concept_id: str | None = None
    concept_ids: tuple[str, ...] = ()
    evidence_type: str = "none"  # "text" | "structured" | "visual" | "none"
    evidences: tuple[dict[str, Any], ...] = ()
    text_evidences: tuple[dict[str, Any], ...] = ()
    image_evidences: tuple[dict[str, Any], ...] = ()
    rule_refs: tuple[str, ...] = ()
    missing_reason: str | None = None
    raw_value: str | None = None
    canonical_value: str | None = None
    open_rule_id: str | None = None
    raw_concept_id: str | None = None

    @property
    def is_text_or_structured(self) -> bool:
        return self.evidence_type in ("text", "structured")

    @property
    def is_visual(self) -> bool:
        return self.evidence_type == "visual"


@dataclass(frozen=True, slots=True)
class GoldRecord:
    record_id: str
    role: str  # "positive" | "hard_negative"
    stratum: str
    category_concept_id: str
    attributes: dict[str, GoldSlot]
    lexicon_version: str | None = None
    schema_version: str = TRUTH_SCHEMA_VERSION
    dataset_name: str = ""
    is_hard_negative: bool = False
    hard_negative_stratum: str | None = None
    category_slot: GoldSlot | None = None
    annotation_meta: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class PredictionRecord:
    record_id: str
    item_status: str  # "ok" | "FAILED" | raw non-ok status preserved for A11
    category: str | None
    attributes: dict[str, Any]
    groups: dict[str, Any]
    # Pre-paired multi-value (raw_val, group_id) lists preserved BEFORE any sorting
    paired_multivalue: dict[str, tuple[tuple[str, str | None], ...]] = field(default_factory=dict)
    scalar_group_collapsed_multivalue: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LedgerGroupRecord:
    group_id: str
    attr_code: str = ""
    status: str = "active"
    recorded_hit_count: Any = None
    has_recorded_field: bool = True
    item_keys: list[str] | None = None
    has_item_keys: bool = False
    distinct_item_count: Any = None
    has_distinct_item_count: bool = False


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    recorded_source: str
    actual_source: str
    groups: tuple[LedgerGroupRecord, ...]
    actual_only_group_ids: tuple[str, ...] = ()
    recorded_only_group_ids: tuple[str, ...] = ()
    schema_version: str = "attr-ledger-v3"


@dataclass(frozen=True, slots=True)
class FaultInjection:
    record_id: str
    fault_type: str  # "timeout" | "upstream_error" | "json_parse_error" | ...
    scope: str  # "record" | "attribute"
    attr_code: str | None = None


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _is_multi_value_attr(attr_code: str, lexicon: ConceptLexicon | None = None) -> bool:
    if lexicon is not None and attr_code in lexicon.attribute_rules:
        return bool(lexicon.attribute_rules[attr_code].get("multi_value", False))
    return attr_code == "functions"


def _is_open_value_attr(attr_code: str, lexicon: ConceptLexicon | None = None) -> bool:
    if lexicon is not None:
        return lexicon.is_open_value_attr(attr_code)
    return attr_code in ALL_OPEN_VALUE_ATTRS


def get_category_attributes(category_label: str, lexicon: ConceptLexicon | None = None) -> tuple[str, ...]:
    if lexicon is not None and category_label in lexicon.category_attributes:
        return tuple(lexicon.category_attributes[category_label])
    return CATEGORY_ATTRIBUTES.get(category_label, ())


def get_vision_allowed_attributes(category_label: str, lexicon: ConceptLexicon | None = None) -> frozenset[str]:
    if lexicon is not None and category_label in lexicon.vision_allowed_attributes:
        return frozenset(lexicon.vision_allowed_attributes[category_label])
    return VISION_ALLOWED_ATTRIBUTES.get(category_label, frozenset())


def get_allowed_image_parts(
    attr_code: str,
    category_label: str | None = None,
) -> frozenset[str] | None:
    """Return allowed `image_evidence.part` values for `(category_label, attr_code)` per `truth_schema_v3.json`."""
    if attr_code == "color":
        if category_label and category_label in CATEGORY_COLOR_IMAGE_PARTS:
            return CATEGORY_COLOR_IMAGE_PARTS[category_label]
        return COLOR_BODY_IMAGE_PARTS
    return ATTRIBUTE_ALLOWED_IMAGE_PARTS.get(attr_code)


def _validate_text_evidence(ev: Any, *, ctx: str) -> dict[str, Any]:
    if not isinstance(ev, dict):
        raise SchemaValidationError(f"{ctx} text_evidence must be an object.")
    missing = sorted(_REQUIRED_TEXT_EV_KEYS - set(ev.keys()))
    if missing:
        raise SchemaValidationError(f"{ctx} text_evidence missing required field(s): {missing}")
    extra = sorted(set(ev.keys()) - _ALLOWED_TEXT_EV_KEYS)
    if extra:
        raise SchemaValidationError(f"{ctx} text_evidence has unexpected field(s): {extra}")

    src_type = ev["source_type"]
    if not isinstance(src_type, str) or src_type not in VALID_TEXT_SOURCE_TYPES:
        raise SchemaValidationError(f"{ctx} text_evidence invalid source_type={src_type!r}")

    ptr = ev["json_pointer"]
    if not isinstance(ptr, str) or not JSON_POINTER_RE.match(ptr):
        raise SchemaValidationError(f"{ctx} text_evidence invalid json_pointer={ptr!r}; must start with '/'")

    frag = ev["verbatim_fragment"]
    if not isinstance(frag, str) or len(frag) < 1:
        raise SchemaValidationError(f"{ctx} text_evidence verbatim_fragment must be non-empty string")

    occ = ev["occurrence_index"]
    if not _is_strict_int(occ) or occ < 0:
        raise SchemaValidationError(f"{ctx} text_evidence occurrence_index must be integer >= 0, got {occ!r}")

    if "part" in ev and not isinstance(ev["part"], str):
        raise SchemaValidationError(f"{ctx} text_evidence 'part' must be string")

    if "span_codepoints" in ev:
        span = ev["span_codepoints"]
        if (
            not isinstance(span, list)
            or len(span) != 2
            or not all(_is_strict_int(x) and x >= 0 for x in span)
        ):
            raise SchemaValidationError(f"{ctx} text_evidence span_codepoints must be [int>=0, int>=0], got {span!r}")

    return dict(ev)


def _validate_image_evidence(
    ev: Any,
    *,
    ctx: str,
    allowed_parts: frozenset[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(ev, dict):
        raise SchemaValidationError(f"{ctx} image_evidence must be an object.")
    missing = sorted(_REQUIRED_IMAGE_EV_KEYS - set(ev.keys()))
    if missing:
        raise SchemaValidationError(f"{ctx} image_evidence missing required field(s): {missing}")
    extra = sorted(set(ev.keys()) - _ALLOWED_IMAGE_EV_KEYS)
    if extra:
        raise SchemaValidationError(f"{ctx} image_evidence has unexpected field(s): {extra}")

    idx = ev["image_index"]
    if not _is_strict_int(idx) or idx < 0:
        raise SchemaValidationError(f"{ctx} image_evidence image_index must be integer >= 0, got {idx!r}")

    sha = ev["image_sha256"]
    if not isinstance(sha, str) or not IMAGE_SHA256_RE.fullmatch(sha):
        raise SchemaValidationError(f"{ctx} image_evidence invalid image_sha256={sha!r}")

    part = ev["part"]
    if not isinstance(part, str) or part not in VALID_IMAGE_PARTS:
        raise SchemaValidationError(f"{ctx} image_evidence invalid part={part!r}")
    if allowed_parts is not None and part not in allowed_parts:
        raise SchemaValidationError(
            f"{ctx} image_evidence part={part!r} does not match attribute; "
            f"expected one of {sorted(allowed_parts)}"
        )

    if "is_disputed_visual" in ev and not isinstance(ev["is_disputed_visual"], bool):
        raise SchemaValidationError(f"{ctx} image_evidence is_disputed_visual must be boolean")

    if ev.get("is_disputed_visual") is True and "bbox_norm" not in ev:
        raise SchemaValidationError(
            f"{ctx} image_evidence with is_disputed_visual=true requires 'bbox_norm'"
        )

    if "bbox_norm" in ev:
        bbox = ev["bbox_norm"]
        if (
            not isinstance(bbox, list)
            or len(bbox) != 4
            or not all(_is_strict_number(x) and 0.0 <= float(x) <= 1.0 for x in bbox)
        ):
            raise SchemaValidationError(f"{ctx} image_evidence bbox_norm must be 4 numbers in [0, 1], got {bbox!r}")
        left, top, right, bottom = (float(x) for x in bbox)
        if not (left < right and top < bottom):
            raise SchemaValidationError(
                f"{ctx} image_evidence bbox_norm must satisfy left < right and top < bottom, got {bbox!r}"
            )

    return dict(ev)


def _validate_slot_common(
    slot_raw: Any,
    *,
    allowed_keys: frozenset[str],
    ctx: str,
    allowed_image_parts: frozenset[str] | None = None,
) -> tuple[str, str, tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], tuple[str, ...], str | None]:
    if not isinstance(slot_raw, dict):
        raise SchemaValidationError(f"{ctx} must be an object.")

    bad_legacy = sorted(FORBIDDEN_LEGACY_SLOT_KEYS.intersection(slot_raw.keys()))
    if bad_legacy:
        raise SchemaValidationError(f"{ctx} contains forbidden legacy field(s): {bad_legacy}")

    missing = sorted(_REQUIRED_SLOT_KEYS - set(slot_raw.keys()))
    if missing:
        raise SchemaValidationError(f"{ctx} missing required field(s): {missing}")

    extra = sorted(set(slot_raw.keys()) - allowed_keys)
    if extra:
        raise SchemaValidationError(f"{ctx} contains disallowed/mismatched field(s): {extra}")

    raw_status = slot_raw["status"]
    if not isinstance(raw_status, str) or raw_status not in VALID_TRUTH_SLOT_STATUSES:
        raise SchemaValidationError(
            f"{ctx} invalid status={raw_status!r}; expected one of {sorted(VALID_TRUTH_SLOT_STATUSES)}"
        )
    if raw_status == "ok":
        internal_status = "value"
    elif raw_status == "MISSING":
        internal_status = "MISSING"
    else:
        internal_status = "unverifiable"

    raw_text_evs = slot_raw["text_evidences"]
    if not isinstance(raw_text_evs, list):
        raise SchemaValidationError(f"{ctx} text_evidences must be a list.")
    text_evs = tuple(_validate_text_evidence(ev, ctx=f"{ctx}.text_evidences[{i}]") for i, ev in enumerate(raw_text_evs))

    raw_img_evs = slot_raw["image_evidences"]
    if not isinstance(raw_img_evs, list):
        raise SchemaValidationError(f"{ctx} image_evidences must be a list.")
    img_evs = tuple(
        _validate_image_evidence(ev, ctx=f"{ctx}.image_evidences[{i}]", allowed_parts=allowed_image_parts)
        for i, ev in enumerate(raw_img_evs)
    )

    rule_refs: tuple[str, ...] = ()
    if "rule_refs" in slot_raw:
        rr = slot_raw["rule_refs"]
        if not isinstance(rr, list) or any(not isinstance(x, str) for x in rr):
            raise SchemaValidationError(f"{ctx} rule_refs must be a list of strings.")
        rule_refs = tuple(rr)

    missing_reason: str | None = None
    if "missing_reason" in slot_raw:
        mr = slot_raw["missing_reason"]
        if mr is not None and not isinstance(mr, str):
            raise SchemaValidationError(f"{ctx} missing_reason must be string or null.")
        missing_reason = mr

    return raw_status, internal_status, text_evs, img_evs, rule_refs, missing_reason


def _derive_evidence_type(
    internal_status: str,
    text_evs: tuple[dict[str, Any], ...],
    img_evs: tuple[dict[str, Any], ...],
    *,
    is_vision_allowed: bool,
) -> str:
    """Derive scoring pool evidence_type from `text_evidences` and `image_evidences` (R2.1 / R2.2)."""
    if text_evs:
        if all(ev.get("source_type") == "structured" for ev in text_evs):
            return "structured"
        return "text"
    if img_evs:
        return "visual"
    if internal_status == "MISSING":
        return "none"
    if internal_status == "unverifiable":
        return "visual" if is_vision_allowed else "none"
    return "text"


def validate_gold_record(
    raw: dict[str, Any],
    *,
    lexicon: ConceptLexicon | None = None,
    enforce_vision_whitelist: bool = True,
) -> GoldRecord:
    """Validate and parse a single Gold record strictly per `docs/attr-vocab/v3/truth_schema_v3.json`."""
    if not isinstance(raw, dict):
        raise SchemaValidationError("Gold record must be a JSON object.")

    bad_rec_keys = sorted(FORBIDDEN_LEGACY_RECORD_KEYS.intersection(raw.keys()))
    if bad_rec_keys:
        raise SchemaValidationError(
            f"Gold record '{raw.get('record_id')}' contains forbidden legacy field(s): {bad_rec_keys}"
        )

    missing_root = sorted(_REQUIRED_ROOT_KEYS - set(raw.keys()))
    if missing_root:
        raise SchemaValidationError(
            f"Gold record '{raw.get('record_id')}' missing required field(s): {missing_root}"
        )

    extra_root = sorted(set(raw.keys()) - _ALLOWED_ROOT_KEYS)
    if extra_root:
        raise SchemaValidationError(
            f"Gold record '{raw.get('record_id')}' contains unexpected root field(s): {extra_root}"
        )

    schema_ver = raw["schema_version"]
    if not isinstance(schema_ver, str) or schema_ver != TRUTH_SCHEMA_VERSION:
        raise SchemaValidationError(
            f"Unsupported gold schema_version={schema_ver!r}; expected {TRUTH_SCHEMA_VERSION!r}."
        )

    rec_id = raw["record_id"]
    if not isinstance(rec_id, str) or not RECORD_ID_RE.fullmatch(rec_id):
        raise SchemaValidationError(
            f"Gold record invalid record_id={rec_id!r}; expected pattern '^rec_[0-9a-f]{{8,}}$'."
        )

    dataset_name = raw["dataset_name"]
    if not isinstance(dataset_name, str) or dataset_name not in VALID_DATASET_NAMES:
        raise SchemaValidationError(
            f"Gold record '{rec_id}' invalid dataset_name={dataset_name!r}; "
            f"expected one of {sorted(VALID_DATASET_NAMES)}."
        )

    is_hn = raw["is_hard_negative"]
    if not isinstance(is_hn, bool):
        raise SchemaValidationError(f"Gold record '{rec_id}' field 'is_hard_negative' must be boolean.")

    hn_stratum: str | None = None
    if "hard_negative_stratum" in raw:
        hns = raw["hard_negative_stratum"]
        if hns is not None and not isinstance(hns, str):
            raise SchemaValidationError(f"Gold record '{rec_id}' hard_negative_stratum must be string or null.")
        hn_stratum = hns

    ann_meta: dict[str, Any] | None = None
    if "annotation_meta" in raw:
        am = raw["annotation_meta"]
        if not isinstance(am, dict):
            raise SchemaValidationError(f"Gold record '{rec_id}' annotation_meta must be an object.")
        bad_am = sorted(FORBIDDEN_LEGACY_RECORD_KEYS.intersection(am.keys()))
        if bad_am:
            raise SchemaValidationError(f"Gold record '{rec_id}' annotation_meta has legacy field(s): {bad_am}")
        for mk in ("annotator", "annotated_at", "notes"):
            if mk in am and not isinstance(am[mk], str):
                raise SchemaValidationError(f"Gold record '{rec_id}' annotation_meta.{mk} must be string.")
        ann_meta = dict(am)

    # Validate top-level `category` concept_slot
    cat_raw = raw["category"]
    cat_raw_status, cat_internal_status, cat_text_evs, cat_img_evs, cat_rrefs, cat_mr = _validate_slot_common(
        cat_raw,
        allowed_keys=_CONCEPT_SLOT_KEYS,
        ctx=f"Gold record '{rec_id}'.category",
        allowed_image_parts=get_allowed_image_parts("category"),
    )
    if cat_raw_status != "ok":
        raise SchemaValidationError(
            f"Gold record '{rec_id}'.category must have status='ok', got {cat_raw_status!r}."
        )
    cat_cid_val = cat_raw.get("concept_id")
    if not isinstance(cat_cid_val, str) or not cat_cid_val.strip():
        raise SchemaValidationError(f"Gold record '{rec_id}'.category requires non-empty string 'concept_id'.")
    cat_cid = cat_cid_val.strip()
    if lexicon is not None and not lexicon.is_concept_applicable("category", cat_cid):
        raise SchemaValidationError(
            f"Gold record '{rec_id}'.category references unknown or non-category concept_id={cat_cid!r}."
        )
    cat_slot = GoldSlot(
        status=cat_internal_status,
        concept_id=cat_cid,
        concept_ids=(),
        evidence_type=_derive_evidence_type(cat_internal_status, cat_text_evs, cat_img_evs, is_vision_allowed=True),
        evidences=cat_text_evs + cat_img_evs,
        text_evidences=cat_text_evs,
        image_evidences=cat_img_evs,
        rule_refs=cat_rrefs,
        missing_reason=cat_mr,
        raw_concept_id=cat_cid,
    )

    role = "hard_negative" if is_hn else "positive"
    cat_label = (
        lexicon.get_category_label(cat_cid)
        if lexicon is not None
        else _FALLBACK_CATEGORY_ID_TO_LABEL.get(cat_cid, cat_cid)
    )
    vision_allowed = get_vision_allowed_attributes(cat_label, lexicon)

    raw_attrs = raw["attributes"]
    if not isinstance(raw_attrs, dict):
        raise SchemaValidationError(f"Gold record '{rec_id}' field 'attributes' must be an object.")

    slots: dict[str, GoldSlot] = {}
    for attr_code, slot_raw in raw_attrs.items():
        acode = str(attr_code).strip()
        if not acode:
            raise SchemaValidationError(f"Gold record '{rec_id}' has empty attribute name.")
        ctx = f"Gold record '{rec_id}'.attributes.{acode}"

        is_open = _is_open_value_attr(acode, lexicon)
        is_multi = _is_multi_value_attr(acode, lexicon)
        is_vis_allowed = acode in vision_allowed

        if is_open:
            allowed_keys = _OPEN_VALUE_SLOT_KEYS
        elif is_multi:
            allowed_keys = _MULTI_CONCEPT_SLOT_KEYS
        else:
            allowed_keys = _CONCEPT_SLOT_KEYS

        raw_status, internal_status, text_evs, img_evs, rrefs, mr = _validate_slot_common(
            slot_raw,
            allowed_keys=allowed_keys,
            ctx=ctx,
            allowed_image_parts=get_allowed_image_parts(acode, cat_label),
        )

        if enforce_vision_whitelist and role == "positive" and img_evs and not is_vis_allowed:
            raise SchemaValidationError(
                f"{ctx} has image_evidences on text-only attribute (category={cat_label!r})."
            )

        ev_type = _derive_evidence_type(internal_status, text_evs, img_evs, is_vision_allowed=is_vis_allowed)
        all_evs = text_evs + img_evs

        if is_open:
            rv = slot_raw.get("raw_value")
            cv = slot_raw.get("canonical_value")
            orid = slot_raw.get("open_rule_id")
            if rv is not None and not isinstance(rv, str):
                raise SchemaValidationError(f"{ctx} raw_value must be string or null.")
            if cv is not None and not isinstance(cv, str):
                raise SchemaValidationError(f"{ctx} canonical_value must be string or null.")
            if orid is not None and not isinstance(orid, str):
                raise SchemaValidationError(f"{ctx} open_rule_id must be string or null.")

            if internal_status == "value":
                if not isinstance(cv, str) or not cv.strip():
                    raise SchemaValidationError(f"{ctx} with status='ok' requires non-empty string 'canonical_value'.")
                parsed = parse_open_value(
                    acode,
                    cv,
                    key_prefix=lexicon.open_value_key_prefix(acode) if lexicon is not None else None,
                    norm_config=lexicon.norm_config if lexicon is not None else None,
                    open_rules=lexicon.open_value_rules if lexicon is not None else None,
                )
                if not parsed.ok or parsed.canonical_key is None:
                    raise SchemaValidationError(
                        f"{ctx} canonical_value={cv!r} fails open_value_rules validation ({parsed.reason})."
                    )
                slot = GoldSlot(
                    status="value",
                    concept_id=parsed.canonical_key,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                    raw_value=rv,
                    canonical_value=cv,
                    open_rule_id=orid,
                )
            else:
                if cv not in (None, ""):
                    raise SchemaValidationError(
                        f"{ctx} with status={raw_status!r} must have null/empty canonical_value, got {cv!r}."
                    )
                slot = GoldSlot(
                    status=internal_status,
                    concept_id=None,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                    raw_value=rv,
                    canonical_value=None,
                    open_rule_id=orid,
                )

        elif is_multi:
            cids_val = slot_raw.get("concept_ids")
            if cids_val is not None:
                if not isinstance(cids_val, list) or any(not isinstance(x, str) for x in cids_val):
                    raise SchemaValidationError(f"{ctx} concept_ids must be a list of strings.")
            if internal_status == "value":
                if not isinstance(cids_val, list) or not cids_val:
                    raise SchemaValidationError(f"{ctx} with status='ok' requires non-empty 'concept_ids'.")
                clean_cids: list[str] = []
                for c in cids_val:
                    cs = c.strip()
                    if not cs:
                        raise SchemaValidationError(f"{ctx} contains empty concept_id in concept_ids.")
                    if lexicon is not None and not lexicon.is_concept_applicable(acode, cs):
                        raise SchemaValidationError(
                            f"{ctx} unknown or inapplicable concept_id={cs!r} for attr '{acode}'."
                        )
                    clean_cids.append(lexicon.resolve_concept_id(acode, cs) if lexicon is not None else cs)
                slot = GoldSlot(
                    status="value",
                    concept_id=None,
                    concept_ids=tuple(clean_cids),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                )
            else:
                if isinstance(cids_val, list) and len(cids_val) > 0:
                    raise SchemaValidationError(
                        f"{ctx} with status={raw_status!r} must have empty concept_ids."
                    )
                slot = GoldSlot(
                    status=internal_status,
                    concept_id=None,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                )

        else:
            cid_val = slot_raw.get("concept_id")
            if cid_val is not None and not isinstance(cid_val, str):
                raise SchemaValidationError(f"{ctx} concept_id must be string or null.")
            if internal_status == "value":
                if not isinstance(cid_val, str) or not cid_val.strip():
                    raise SchemaValidationError(f"{ctx} with status='ok' requires non-empty string 'concept_id'.")
                cs = cid_val.strip()
                if lexicon is not None and not lexicon.is_concept_applicable(acode, cs):
                    raise SchemaValidationError(
                        f"{ctx} unknown or inapplicable concept_id={cs!r} for attr '{acode}'."
                    )
                resolved_cid = lexicon.resolve_concept_id(acode, cs) if lexicon is not None else cs
                slot = GoldSlot(
                    status="value",
                    concept_id=resolved_cid,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                    raw_concept_id=cs,
                )
            else:
                if cid_val not in (None, ""):
                    raise SchemaValidationError(
                        f"{ctx} with status={raw_status!r} must have null/empty concept_id, got {cid_val!r}."
                    )
                slot = GoldSlot(
                    status=internal_status,
                    concept_id=None,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=all_evs,
                    text_evidences=text_evs,
                    image_evidences=img_evs,
                    rule_refs=rrefs,
                    missing_reason=mr,
                )

        slots[acode] = slot

    return GoldRecord(
        record_id=rec_id,
        role=role,
        stratum=hn_stratum or cat_label,
        category_concept_id=cat_cid,
        attributes=slots,
        lexicon_version=lexicon.lexicon_version if lexicon is not None else None,
        schema_version=schema_ver,
        dataset_name=dataset_name,
        is_hard_negative=is_hn,
        hard_negative_stratum=hn_stratum,
        category_slot=cat_slot,
        annotation_meta=ann_meta,
    )


def validate_prediction_record(
    raw: dict[str, Any],
    *,
    lexicon: ConceptLexicon | None = None,
) -> PredictionRecord:
    """Validate a prediction record and pair multi-value elements with group IDs BEFORE any sorting."""
    if not isinstance(raw, dict):
        raise SchemaValidationError("Prediction record must be a JSON object.")
    rec_id = str(raw.get("record_id") or "").strip()
    if not rec_id:
        raise SchemaValidationError("Prediction record missing non-empty 'record_id'.")

    item_status = str(raw.get("item_status") if raw.get("item_status") is not None else "ok").strip()
    cat_raw = raw.get("category")
    category = str(cat_raw) if cat_raw is not None else None

    attrs = raw.get("attributes")
    if attrs is None:
        attrs = {}
    if not isinstance(attrs, dict):
        raise SchemaValidationError(f"Prediction '{rec_id}' field 'attributes' must be a dict.")

    groups = raw.get("groups")
    if groups is None:
        groups = {}
    if not isinstance(groups, dict):
        raise SchemaValidationError(f"Prediction '{rec_id}' field 'groups' must be a dict.")

    norm_cfg = lexicon.norm_config if lexicon is not None else None
    paired_mv: dict[str, tuple[tuple[str, str | None], ...]] = {}
    collapsed_mv: dict[str, str] = {}

    for acode, val in attrs.items():
        is_mv = _is_multi_value_attr(acode, lexicon) or isinstance(val, list)
        if not is_mv:
            continue
        sentinel = detect_status_sentinel(val, config=norm_cfg)
        if sentinel is not None:
            continue
        if isinstance(val, str):
            val_list = [val]
        elif isinstance(val, list):
            if any(not isinstance(x, str) for x in val):
                raise SchemaValidationError(
                    f"Prediction '{rec_id}' multi-value attr '{acode}' contains non-string element: {val!r}"
                )
            val_list = list(val)
        else:
            raise SchemaValidationError(
                f"Prediction '{rec_id}' multi-value attr '{acode}' has unsupported type {type(val).__name__}."
            )

        g_entry = groups.get(acode)
        if g_entry is None:
            paired_mv[acode] = tuple((v, None) for v in val_list)
        elif isinstance(g_entry, list):
            if len(g_entry) != len(val_list):
                raise SchemaValidationError(
                    f"Prediction '{rec_id}' multi-value attr '{acode}' group list length mismatch: "
                    f"{len(g_entry)} != {len(val_list)}."
                )
            pairs: list[tuple[str, str | None]] = []
            for v, g in zip(val_list, g_entry):
                if g is None or (isinstance(g, str) and not g.strip()):
                    pairs.append((v, None))
                elif isinstance(g, str):
                    pairs.append((v, g.strip()))
                else:
                    raise SchemaValidationError(
                        f"Prediction '{rec_id}' multi-value attr '{acode}' invalid group element: {g!r}"
                    )
            paired_mv[acode] = tuple(pairs)
        elif isinstance(g_entry, dict):
            pairs = []
            for v in val_list:
                gv = g_entry.get(v)
                if gv is None or (isinstance(gv, str) and not gv.strip()):
                    pairs.append((v, None))
                elif isinstance(gv, str):
                    pairs.append((v, gv.strip()))
                else:
                    raise SchemaValidationError(
                        f"Prediction '{rec_id}' multi-value attr '{acode}' invalid dict group value: {gv!r}"
                    )
            paired_mv[acode] = tuple(pairs)
        elif isinstance(g_entry, str) and g_entry.strip():
            gid_s = g_entry.strip()
            collapsed_mv[acode] = gid_s
            paired_mv[acode] = tuple((v, gid_s) for v in val_list)
        else:
            raise SchemaValidationError(
                f"Prediction '{rec_id}' multi-value attr '{acode}' unsupported groups entry: {g_entry!r}"
            )

    return PredictionRecord(
        record_id=rec_id,
        item_status=item_status,
        category=category,
        attributes=dict(attrs),
        groups=dict(groups),
        paired_multivalue=paired_mv,
        scalar_group_collapsed_multivalue=collapsed_mv,
    )


def load_gold_jsonl(
    path: str | Path,
    *,
    lexicon: ConceptLexicon | None = None,
    enforce_vision_whitelist: bool = True,
) -> list[GoldRecord]:
    p = Path(path).expanduser().resolve()
    records: list[GoldRecord] = []
    seen: set[str] = set()
    with p.open("r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError as exc:
                raise SchemaValidationError(f"Invalid JSON on gold line {line_no}: {exc}") from exc
            rec = validate_gold_record(
                obj,
                lexicon=lexicon,
                enforce_vision_whitelist=enforce_vision_whitelist,
            )
            if rec.record_id in seen:
                raise SchemaValidationError(f"Duplicate record_id in gold JSONL: {rec.record_id}")
            seen.add(rec.record_id)
            records.append(rec)
    return records


def load_predictions_jsonl(
    path: str | Path,
    *,
    lexicon: ConceptLexicon | None = None,
) -> dict[str, PredictionRecord]:
    p = Path(path).expanduser().resolve()
    preds: dict[str, PredictionRecord] = {}
    with p.open("r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError as exc:
                raise SchemaValidationError(f"Invalid JSON on predictions line {line_no}: {exc}") from exc
            rec = validate_prediction_record(obj, lexicon=lexicon)
            if rec.record_id in preds:
                raise SchemaValidationError(f"Duplicate record_id in predictions JSONL: {rec.record_id}")
            preds[rec.record_id] = rec
    return preds


def parse_ledger_snapshot(raw: dict[str, Any]) -> LedgerSnapshot:
    if not isinstance(raw, dict):
        raise SchemaValidationError("Ledger snapshot must be a JSON object.")
    rec_src = str(raw.get("recorded_source") or "missing").strip()
    act_src = str(raw.get("actual_source") or "missing").strip()
    raw_groups = raw.get("groups")
    if not isinstance(raw_groups, list):
        raise SchemaValidationError("Ledger snapshot 'groups' must be a list.")

    parsed_groups: list[LedgerGroupRecord] = []
    seen_gids: set[str] = set()
    for idx, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            raise SchemaValidationError(f"Ledger snapshot groups[{idx}] is not an object.")
        gid = str(g.get("group_id") or "").strip()
        if not gid:
            raise SchemaValidationError(f"Ledger snapshot groups[{idx}] missing group_id.")
        if gid in seen_gids:
            raise SchemaValidationError(f"Duplicate group_id in ledger snapshot: {gid}")
        seen_gids.add(gid)
        has_rec = "recorded_hit_count" in g
        has_keys = "item_keys" in g and g["item_keys"] is not None
        has_cnt = "distinct_item_count" in g and g["distinct_item_count"] is not None
        parsed_groups.append(
            LedgerGroupRecord(
                group_id=gid,
                attr_code=str(g.get("attr_code") or ""),
                status=str(g.get("status") or "active"),
                recorded_hit_count=g.get("recorded_hit_count"),
                has_recorded_field=has_rec,
                item_keys=list(g["item_keys"]) if isinstance(g.get("item_keys"), list) else None,
                has_item_keys=has_keys,
                distinct_item_count=g.get("distinct_item_count"),
                has_distinct_item_count=has_cnt,
            )
        )

    return LedgerSnapshot(
        recorded_source=rec_src,
        actual_source=act_src,
        groups=tuple(parsed_groups),
        actual_only_group_ids=tuple(str(x) for x in (raw.get("actual_only_group_ids") or [])),
        recorded_only_group_ids=tuple(str(x) for x in (raw.get("recorded_only_group_ids") or [])),
        schema_version=str(raw.get("schema_version") or "attr-ledger-v3"),
    )


def load_ledger_snapshot(path: str | Path) -> LedgerSnapshot:
    p = Path(path).expanduser().resolve()
    return parse_ledger_snapshot(json.loads(p.read_text(encoding="utf-8")))


def parse_fault_manifest(raw: dict[str, Any] | list[dict[str, Any]]) -> list[FaultInjection]:
    items = raw.get("injections") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise SchemaValidationError("Fault manifest must contain an 'injections' list.")
    out: list[FaultInjection] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise SchemaValidationError(f"Fault injection [{idx}] is not an object.")
        rid = str(entry.get("record_id") or "").strip()
        ftype = str(entry.get("fault_type") or "").strip()
        scope = str(entry.get("scope") or "record").strip()
        acode = str(entry["attr_code"]).strip() if entry.get("attr_code") else None
        if not rid or not ftype:
            raise SchemaValidationError(f"Fault injection [{idx}] requires record_id and fault_type.")
        if scope not in ("record", "attribute"):
            raise SchemaValidationError(f"Fault injection [{idx}] invalid scope={scope!r}.")
        if scope == "attribute" and not acode:
            raise SchemaValidationError(f"Fault injection [{idx}] scope='attribute' requires attr_code.")
        out.append(FaultInjection(record_id=rid, fault_type=ftype, scope=scope, attr_code=acode))
    return out


def load_fault_manifest(path: str | Path) -> list[FaultInjection]:
    p = Path(path).expanduser().resolve()
    return parse_fault_manifest(json.loads(p.read_text(encoding="utf-8")))
