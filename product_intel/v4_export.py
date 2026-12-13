"""V4 engine-agnostic prediction exporter & validator aligned with attr-eval schema v2.

Enforces strict A11 failure projection (never substituting stale cached values)
and proper per-atom multi-value group projection (list[str] or dict[str, str],
never a single concatenated string). Zero hardcoded domain terms.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


# Only explicit "failed" marks a record/slot as FAILED; never rewrite "timeout"/"other" into FAILED (A11).
_EXPLICIT_FAILED_STATUSES = frozenset({"failed"})
_OK_STATUSES = frozenset({"ok", "completed"})
_MISSING_STATUSES = frozenset({"missing", ""})
_UNVERIFIABLE_STATUSES = frozenset({"unverifiable"})


def _project_groups_entry(
    attr_val: Any,
    group_entry: Any,
    *,
    is_multi: bool,
    multi_format: str = "list",
) -> str | list[str] | dict[str, str] | None:
    """Project one attribute's group entry strictly matching attr-eval schema v2.

    For multi-value attributes, NEVER returns a single concatenated string!
    """
    if group_entry is None:
        return None
    if is_multi:
        if isinstance(group_entry, list):
            clean_ids: list[str] = []
            for item in group_entry:
                if isinstance(item, dict):
                    gid = item.get("groupId") or item.get("group_id") or item.get("groupCode")
                    if gid:
                        clean_ids.append(str(gid))
                elif isinstance(item, str) and item.strip():
                    clean_ids.append(item.strip())
            if not clean_ids:
                return None
            if multi_format == "dict" and isinstance(attr_val, list) and len(attr_val) == len(clean_ids):
                return {str(v): g for v, g in zip(attr_val, clean_ids)}
            return clean_ids
        if isinstance(group_entry, dict):
            # Support either {val: gid} map or {"items": [{"value": ..., "groupId": ...}]}
            if "items" in group_entry and isinstance(group_entry["items"], list):
                pairs: list[tuple[str, str]] = []
                for it in group_entry["items"]:
                    if isinstance(it, dict):
                        gid = it.get("groupId") or it.get("group_id") or it.get("groupCode")
                        val = it.get("value") or it.get("canonicalName") or it.get("rawValue") or ""
                        if gid:
                            pairs.append((str(val), str(gid)))
                if not pairs:
                    return None
                if multi_format == "dict":
                    return {v: g for v, g in pairs if v}
                return [g for _, g in pairs]
            if all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in group_entry.items()):
                if multi_format == "list" and isinstance(attr_val, list):
                    aligned = [str(group_entry[v]) for v in attr_val if v in group_entry]
                    return aligned if aligned else None
                return {str(k): str(v) for k, v in group_entry.items()}
        # Reject collapsing multi-value group entry into a single scalar string
        return None

    # Scalar attribute
    if isinstance(group_entry, dict):
        gid = group_entry.get("groupId") or group_entry.get("group_id") or group_entry.get("groupCode")
        return str(gid).strip() if gid and str(gid).strip() else None
    if isinstance(group_entry, str):
        return group_entry.strip() or None
    return None


def result_to_prediction_record(
    item_result: dict[str, Any],
    *,
    multi_group_format: str = "list",
    placeholder_groups: bool = False,
    export_unverifiable_as: str = "MISSING",
) -> dict[str, Any]:
    """Convert one V4 run item result into an attr-eval v3 prediction record.

    Preserves non-ok, non-failed statuses (e.g. `timeout`, `other`) verbatim instead of
    rewriting them to `FAILED` so A11 fault scoring never hides unmapped engine faults.
    """
    record_id = str(item_result.get("recordId") or item_result.get("record_id") or "").strip()
    raw_status_orig = str(item_result.get("status") if item_result.get("status") is not None else "ok").strip()
    raw_status = raw_status_orig.lower()
    is_failed = raw_status in _EXPLICIT_FAILED_STATUSES

    if is_failed:
        attrs_failed: dict[str, Any] = {}
        raw_attrs = item_result.get("attributes") or {}
        if isinstance(raw_attrs, dict):
            for code, slot in raw_attrs.items():
                if isinstance(slot, dict) and str(slot.get("status") or "").strip().lower() in _EXPLICIT_FAILED_STATUSES:
                    attrs_failed[str(code)] = "FAILED"
        raw_cat = item_result.get("category")
        cat_failed = str(raw_cat).strip() if raw_cat is not None and str(raw_cat).strip() else "FAILED"
        return {
            "record_id": record_id,
            "category": cat_failed,
            "item_status": "FAILED",
            "attributes": attrs_failed,
            "groups": {},
        }

    item_status_out = "ok" if raw_status in _OK_STATUSES else (raw_status_orig or "ok")
    category = str(item_result.get("category") or "MISSING").strip() or "MISSING"
    raw_attrs = item_result.get("attributes") or {}
    raw_groups = item_result.get("groups") or {}

    attrs_out: dict[str, Any] = {}
    groups_out: dict[str, str | list[str] | dict[str, str] | None] = {}

    if isinstance(raw_attrs, dict):
        for code, slot in raw_attrs.items():
            acode = str(code)
            if not isinstance(slot, dict):
                continue
            st_orig = str(slot.get("status") if slot.get("status") is not None else "missing").strip()
            st = st_orig.lower()
            is_multi = isinstance(slot.get("value"), list) or bool(slot.get("multiValue"))
            if st in _EXPLICIT_FAILED_STATUSES:
                attrs_out[acode] = "FAILED"
                groups_out[acode] = None
                continue
            if st in _MISSING_STATUSES:
                attrs_out[acode] = "MISSING"
                groups_out[acode] = None
                continue
            if st in _UNVERIFIABLE_STATUSES:
                attrs_out[acode] = str(export_unverifiable_as or "MISSING")
                groups_out[acode] = None
                continue
            if st not in _OK_STATUSES:
                # Preserve non-failed fault/other status verbatim (never rewrite timeout/other -> FAILED)
                raw_v = slot.get("value")
                attrs_out[acode] = raw_v if raw_v not in (None, "") else st_orig
                groups_out[acode] = None
                continue
            val = slot.get("value")
            if val is None or val == "" or val == []:
                attrs_out[acode] = "MISSING"
                groups_out[acode] = None
                continue
            attrs_out[acode] = val

            g_raw = raw_groups.get(acode) if isinstance(raw_groups, dict) else None
            if g_raw is not None:
                groups_out[acode] = _project_groups_entry(
                    val, g_raw, is_multi=is_multi, multi_format=multi_group_format
                )
            elif placeholder_groups:
                if is_multi and isinstance(val, list):
                    if multi_group_format == "dict":
                        groups_out[acode] = {str(v): f"m1_unassigned_{acode}_{idx}" for idx, v in enumerate(val)}
                    else:
                        groups_out[acode] = [f"m1_unassigned_{acode}_{idx}" for idx, _ in enumerate(val)]
                else:
                    groups_out[acode] = None
            else:
                groups_out[acode] = None

    return {
        "record_id": record_id,
        "category": category,
        "item_status": item_status_out,
        "attributes": attrs_out,
        "groups": groups_out,
    }


def validate_v4_prediction_record(rec: dict[str, Any]) -> list[str]:
    """Validate an exported prediction record against attr-eval v2/v3 schema and multi-value group rules."""
    errs: list[str] = []
    if not isinstance(rec, dict):
        return ["Record is not a JSON object"]
    if not rec.get("record_id") or not isinstance(rec["record_id"], str):
        errs.append("Missing or non-string record_id")
    if "category" not in rec or not isinstance(rec["category"], str):
        errs.append("Missing or non-string category")
    if "item_status" in rec and (not isinstance(rec["item_status"], str) or not rec["item_status"].strip()):
        errs.append(f"Invalid item_status: {rec['item_status']!r}")
    attrs = rec.get("attributes")
    if not isinstance(attrs, dict):
        errs.append("Missing or non-dict attributes")
    else:
        for k, v in attrs.items():
            if not isinstance(k, str):
                errs.append(f"Non-string attribute key: {k!r}")
            if v is not None and not isinstance(v, (str, list, int, float)):
                errs.append(f"Unsupported value type for {k}: {type(v).__name__}")
    groups = rec.get("groups")
    if not isinstance(groups, dict):
        errs.append("Missing or non-dict groups")
    else:
        for k, v in groups.items():
            attr_val = attrs.get(k) if isinstance(attrs, dict) else None
            if isinstance(attr_val, list) and isinstance(v, str):
                errs.append(f"Multi-value attribute '{k}' must not encode groups as a single scalar string: {v!r}")
                continue
            if v is None or isinstance(v, str):
                continue
            if isinstance(v, list):
                if any(not isinstance(x, str) for x in v):
                    errs.append(f"Non-string item in group list for {k}: {v!r}")
                if isinstance(attr_val, list) and len(v) != len(attr_val):
                    errs.append(f"Multi-value group list length mismatch for '{k}': {len(v)} != {len(attr_val)}")
            elif isinstance(v, dict):
                if any(not isinstance(dk, str) or not isinstance(dv, str) for dk, dv in v.items()):
                    errs.append(f"Non-string key/value in group dict for {k}: {v!r}")
            else:
                errs.append(f"Unsupported group id type for {k}: {type(v).__name__}")
    return errs


def export_v4_predictions_jsonl(
    item_results: list[dict[str, Any]],
    out_path: str | Path,
    *,
    expected_record_ids: list[str] | None = None,
    multi_group_format: str = "list",
    placeholder_groups: bool = False,
    export_unverifiable_as: str = "MISSING",
) -> list[dict[str, Any]]:
    """Project, validate, verify 1-to-1 ID set equality, and write predictions JSONL."""
    exported: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, res in enumerate(item_results):
        pred = result_to_prediction_record(
            res,
            multi_group_format=multi_group_format,
            placeholder_groups=placeholder_groups,
            export_unverifiable_as=export_unverifiable_as,
        )
        errs = validate_v4_prediction_record(pred)
        if errs:
            raise ValueError(f"Invalid exported prediction #{idx} ({pred.get('record_id')}): {'; '.join(errs)}")
        rid = pred["record_id"]
        if rid in seen_ids:
            raise ValueError(f"Duplicate record_id in V4 prediction export: {rid}")
        seen_ids.add(rid)
        exported.append(pred)

    if expected_record_ids is not None:
        exp_set = {str(x) for x in expected_record_ids}
        if seen_ids != exp_set:
            missing = sorted(exp_set - seen_ids)[:10]
            extra = sorted(seen_ids - exp_set)[:10]
            raise ValueError(
                f"Exported record_id set mismatch: missing={missing}, extra={extra}"
            )

    p = Path(out_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        for pred in exported:
            fh.write(json.dumps(pred, ensure_ascii=False, separators=(",", ":")) + "\n")
    return exported
