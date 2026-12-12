"""Strict v3 schemas & loaders for gold truth, predictions, A10 ledger snapshots, and A11 faults.

Key invariants:
- Gold v3 MUST ONLY store concept IDs / open-value canonical keys and evidence metadata;
  any legacy per-item synonym fields (`gold_value`, `acceptable_values`, `acceptable_categories`,
  `item_synonyms`, `synonyms`) are REJECTED immediately with `SchemaValidationError`.
- Multi-value attribute values and groups (`functions`) are paired BEFORE any sorting or deduping.
  List-shaped group arrays with mismatched length raise `SchemaValidationError`.
- Duplicate `record_id` in gold or predictions raises `SchemaValidationError`.
- Lexicon version mismatch between gold and loaded lexicon raises `SchemaValidationError`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from tools.attr_eval.lexicon import ConceptLexicon
from tools.attr_eval.normalize import detect_status_sentinel

# Frozen spec Section 1.2 category -> non-category attributes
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

# Frozen spec Section 1.2 vision-allowed whitelist per category
VISION_ALLOWED_ATTRIBUTES: dict[str, frozenset[str]] = {
    "腕表": frozenset({"dial_color", "dial_shape", "strap_material"}),
    "箱包": frozenset({"bag_style", "color", "hardware_color"}),
    "首饰/饰品": frozenset({"jewelry_style", "color", "gemstone"}),
    "服装": frozenset({"apparel_style", "color"}),
    "鞋靴": frozenset({"shoe_style", "color"}),
    "配饰": frozenset({"accessory_style", "color"}),
}

FORBIDDEN_LEGACY_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "acceptable_categories",
        "item_synonyms",
        "synonyms",
        "gold_category_str",
        "acceptable_values",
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
    }
)

VALID_GOLD_ROLES: frozenset[str] = frozenset({"positive", "hard_negative"})
VALID_GOLD_STATUSES: frozenset[str] = frozenset({"value", "MISSING", "unverifiable"})
VALID_EVIDENCE_TYPES: frozenset[str] = frozenset({"text", "structured", "visual", "none"})


class SchemaValidationError(ValueError):
    """Raised when gold, prediction, ledger, or fault manifest data violates v3 contracts."""


@dataclass(frozen=True, slots=True)
class GoldSlot:
    status: str  # "value" | "MISSING" | "unverifiable"
    concept_id: str | None = None
    concept_ids: tuple[str, ...] = ()
    evidence_type: str = "none"  # "text" | "structured" | "visual" | "none"
    evidences: tuple[dict[str, Any], ...] = ()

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
    schema_version: str = "attr-gold-v3"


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


def _normalize_gold_status(raw: Any) -> str:
    s = str(raw or "").strip()
    if s in ("value", "有值"):
        return "value"
    if s.upper() == "MISSING" or s in ("缺失", "无据"):
        return "MISSING"
    if s in ("unverifiable", "无法判定", "不可辨"):
        return "unverifiable"
    raise SchemaValidationError(f"Invalid gold slot status: {raw!r}")


def _is_multi_value_attr(attr_code: str, lexicon: ConceptLexicon | None = None) -> bool:
    if lexicon is not None and attr_code in lexicon.attribute_rules:
        return bool(lexicon.attribute_rules[attr_code].get("multi_value", False))
    return attr_code == "functions"


def get_category_attributes(category_label: str, lexicon: ConceptLexicon | None = None) -> tuple[str, ...]:
    if lexicon is not None and category_label in lexicon.category_attributes:
        return tuple(lexicon.category_attributes[category_label])
    return CATEGORY_ATTRIBUTES.get(category_label, ())


def get_vision_allowed_attributes(category_label: str, lexicon: ConceptLexicon | None = None) -> frozenset[str]:
    if lexicon is not None and category_label in lexicon.vision_allowed_attributes:
        return frozenset(lexicon.vision_allowed_attributes[category_label])
    return VISION_ALLOWED_ATTRIBUTES.get(category_label, frozenset())


def validate_gold_record(
    raw: dict[str, Any],
    *,
    lexicon: ConceptLexicon | None = None,
    enforce_vision_whitelist: bool = True,
) -> GoldRecord:
    """Validate and parse a single Gold v3 record, rejecting legacy per-item synonym fields."""
    if not isinstance(raw, dict):
        raise SchemaValidationError("Gold record must be a JSON object.")

    bad_rec_keys = sorted(FORBIDDEN_LEGACY_RECORD_KEYS.intersection(raw.keys()))
    if bad_rec_keys:
        raise SchemaValidationError(
            f"Gold record '{raw.get('record_id')}' contains forbidden legacy synonym field(s): {bad_rec_keys}"
        )

    schema_ver = str(raw.get("schema_version") or "attr-gold-v3").strip()
    if schema_ver != "attr-gold-v3":
        raise SchemaValidationError(
            f"Unsupported gold schema_version={schema_ver!r}; expected 'attr-gold-v3'."
        )

    rec_id = str(raw.get("record_id") or "").strip()
    if not rec_id:
        raise SchemaValidationError("Gold record missing non-empty 'record_id'.")

    role = str(raw.get("role") or "positive").strip()
    if role not in VALID_GOLD_ROLES:
        raise SchemaValidationError(f"Gold record '{rec_id}' has invalid role={role!r}.")

    stratum = str(raw.get("stratum") or "").strip()
    lex_ver = str(raw["lexicon_version"]).strip() if raw.get("lexicon_version") else None
    if lexicon is not None and lex_ver is not None and lex_ver != lexicon.lexicon_version:
        raise SchemaValidationError(
            f"Gold record '{rec_id}' lexicon_version={lex_ver!r} != loaded lexicon {lexicon.lexicon_version!r}."
        )

    cat_cid = str(raw.get("category_concept_id") or "").strip()
    if not cat_cid:
        raise SchemaValidationError(f"Gold record '{rec_id}' missing 'category_concept_id'.")
    if lexicon is not None and cat_cid not in lexicon.concepts:
        raise SchemaValidationError(
            f"Gold record '{rec_id}' references unknown category_concept_id={cat_cid!r}."
        )

    cat_label = lexicon.get_category_label(cat_cid) if lexicon is not None else cat_cid
    vision_allowed = get_vision_allowed_attributes(cat_label, lexicon)

    raw_attrs = raw.get("attributes")
    if raw_attrs is None:
        raw_attrs = {}
    if not isinstance(raw_attrs, dict):
        raise SchemaValidationError(f"Gold record '{rec_id}' field 'attributes' must be an object.")

    slots: dict[str, GoldSlot] = {}
    for attr_code, slot_raw in raw_attrs.items():
        acode = str(attr_code).strip()
        if not isinstance(slot_raw, dict):
            raise SchemaValidationError(f"Gold record '{rec_id}' attr '{acode}' must be an object.")
        bad_slot_keys = sorted(FORBIDDEN_LEGACY_SLOT_KEYS.intersection(slot_raw.keys()))
        if bad_slot_keys:
            raise SchemaValidationError(
                f"Gold record '{rec_id}' attr '{acode}' contains forbidden legacy field(s): {bad_slot_keys}"
            )
        status = _normalize_gold_status(slot_raw.get("status"))
        ev_type = str(slot_raw.get("evidence_type") or ("none" if status == "MISSING" else "text")).strip()
        if ev_type not in VALID_EVIDENCE_TYPES:
            raise SchemaValidationError(
                f"Gold record '{rec_id}' attr '{acode}' invalid evidence_type={ev_type!r}."
            )
        if enforce_vision_whitelist and role == "positive" and ev_type == "visual" and acode not in vision_allowed:
            raise SchemaValidationError(
                f"Gold record '{rec_id}' attr '{acode}' has visual evidence on text-only attribute "
                f"(category={cat_label!r})."
            )

        is_multi = _is_multi_value_attr(acode, lexicon)
        cid_val = slot_raw.get("concept_id")
        cids_val = slot_raw.get("concept_ids")

        if status == "value":
            if is_multi:
                if not isinstance(cids_val, list) or not cids_val:
                    raise SchemaValidationError(
                        f"Gold record '{rec_id}' multi-value attr '{acode}' with status='value' requires non-empty 'concept_ids'."
                    )
                clean_cids: list[str] = []
                for c in cids_val:
                    cs = str(c or "").strip()
                    if not cs:
                        raise SchemaValidationError(
                            f"Gold record '{rec_id}' multi-value attr '{acode}' has empty concept_id."
                        )
                    if lexicon is not None and not lexicon.is_open_value_attr(acode) and cs not in lexicon.concepts:
                        raise SchemaValidationError(
                            f"Gold record '{rec_id}' attr '{acode}' unknown concept_id={cs!r}."
                        )
                    clean_cids.append(cs)
                slot = GoldSlot(
                    status="value",
                    concept_id=None,
                    concept_ids=tuple(clean_cids),
                    evidence_type=ev_type,
                    evidences=tuple(slot_raw.get("evidences") or ()),
                )
            else:
                cs = str(cid_val or "").strip()
                if not cs:
                    raise SchemaValidationError(
                        f"Gold record '{rec_id}' attr '{acode}' with status='value' requires non-empty 'concept_id'."
                    )
                if lexicon is not None and not lexicon.is_open_value_attr(acode) and cs not in lexicon.concepts:
                    raise SchemaValidationError(
                        f"Gold record '{rec_id}' attr '{acode}' unknown concept_id={cs!r}."
                    )
                slot = GoldSlot(
                    status="value",
                    concept_id=cs,
                    concept_ids=(),
                    evidence_type=ev_type,
                    evidences=tuple(slot_raw.get("evidences") or ()),
                )
        else:
            if cid_val not in (None, "") or (isinstance(cids_val, list) and len(cids_val) > 0):
                raise SchemaValidationError(
                    f"Gold record '{rec_id}' attr '{acode}' with status={status!r} must have empty concept_id(s)."
                )
            slot = GoldSlot(
                status=status,
                concept_id=None,
                concept_ids=(),
                evidence_type=ev_type,
                evidences=tuple(slot_raw.get("evidences") or ()),
            )
        slots[acode] = slot

    return GoldRecord(
        record_id=rec_id,
        role=role,
        stratum=stratum or cat_label,
        category_concept_id=cat_cid,
        attributes=slots,
        lexicon_version=lex_ver,
        schema_version=schema_ver,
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

    paired_mv: dict[str, tuple[tuple[str, str | None], ...]] = {}
    collapsed_mv: dict[str, str] = {}

    for acode, val in attrs.items():
        is_mv = _is_multi_value_attr(acode, lexicon) or isinstance(val, list)
        if not is_mv:
            continue
        sentinel = detect_status_sentinel(val)
        if sentinel is not None:
            continue
        if isinstance(val, str):
            # Single string in multi-value attribute (e.g. non-split string); keep as 1-element list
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
            # Scalar collapse on a multi-value attribute: record collapse so A6 catches wrong merge!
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
