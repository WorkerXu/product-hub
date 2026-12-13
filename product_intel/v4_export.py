"""V4 engine-agnostic prediction exporter, validator, and SQLite group-index exporter.

Enforces:
- Strict A11 failure projection (never substituting stale cached values).
- Per-atom multi-value group projection (`list[str | None]` or `dict[str, str | None]`,
  never a single concatenated string), preserving explicit `null` slots.
- M2 §4.3 OOV boundary: pending-only OOV exports `attributes[code] = "MISSING"` and
  `groups[code] = null` (internal pending OOV groups are NEVER leaked as business targets).
- Prefers deterministic `groupCode` over physical `groupId`, falling back to `groupId`
  when `groupCode` is absent.
- Single read-only SQLite snapshot export for `--export-group-index`.

Zero hardcoded domain terms. Stdlib-only imports so standalone attr-eval loaders can import it.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable


# Only explicit "failed" marks a record/slot as FAILED; never rewrite "timeout"/"other" into FAILED (A11).
_EXPLICIT_FAILED_STATUSES = frozenset({"failed"})
_OK_STATUSES = frozenset({"ok", "completed"})
_MISSING_STATUSES = frozenset({"missing", ""})
_UNVERIFIABLE_STATUSES = frozenset({"unverifiable"})


def _is_pending_group_dict(item: dict[str, Any]) -> bool:
    if item.get("isPendingOov"):
        return True
    st = str(item.get("status") or "").strip().lower()
    return st == "pending"


def _extract_projected_group_token(item: Any) -> str | None:
    """Return projected group identifier (`groupCode` preferred, else `groupId`), or None for pending OOV / empty."""
    if item is None:
        return None
    if isinstance(item, dict):
        if _is_pending_group_dict(item):
            return None
        gid = item.get("groupCode") or item.get("group_code") or item.get("groupId") or item.get("group_id")
        s = str(gid).strip() if gid is not None else ""
        return s or None
    if isinstance(item, str):
        return item.strip() or None
    return None


def _project_groups_entry(
    attr_val: Any,
    group_entry: Any,
    *,
    is_multi: bool,
    multi_format: str = "list",
) -> str | list[str | None] | dict[str, str | None] | None:
    """Project one attribute's group entry strictly matching attr-eval schema v2/v3.

    - For multi-value attributes, NEVER returns a single concatenated string.
    - Preserves explicit `None` (`null`) positions aligned 1-to-1 with `attr_val`.
    - Pending OOV entries are ALWAYS projected to `None` (never exposed as business targets).
    """
    if group_entry is None:
        return None
    if is_multi:
        if isinstance(group_entry, list):
            proj_list: list[str | None] = [_extract_projected_group_token(item) for item in group_entry]
            if not proj_list or all(x is None for x in proj_list):
                return None
            if multi_format == "dict" and isinstance(attr_val, list) and len(attr_val) == len(proj_list):
                return {str(v): g for v, g in zip(attr_val, proj_list)}
            return proj_list
        if isinstance(group_entry, dict):
            # Wrapped list {"items": [...], "pending": [...]} -> project ONLY active "items" (ignore "pending")!
            if "items" in group_entry and isinstance(group_entry["items"], list):
                items_in = group_entry["items"]
                proj_vals: list[tuple[str, str | None]] = []
                for idx, it in enumerate(items_in):
                    tok = _extract_projected_group_token(it)
                    if isinstance(it, dict):
                        val_s = str(it.get("value") or it.get("canonicalName") or it.get("rawValue") or "")
                    elif isinstance(attr_val, list) and idx < len(attr_val):
                        val_s = str(attr_val[idx])
                    else:
                        val_s = ""
                    proj_vals.append((val_s, tok))
                if not proj_vals or all(g is None for _, g in proj_vals):
                    return None
                if multi_format == "dict":
                    return {v: g for v, g in proj_vals if v}
                return [g for _, g in proj_vals]
            # Direct {value: group_token} map
            if all(isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in group_entry.items()):
                cleaned = {str(k): (v.strip() or None) if isinstance(v, str) else None for k, v in group_entry.items()}
                if all(v is None for v in cleaned.values()):
                    return None
                if multi_format == "list" and isinstance(attr_val, list):
                    aligned: list[str | None] = [cleaned.get(str(v)) for v in attr_val]
                    return aligned if any(x is not None for x in aligned) else None
                return cleaned
        # Reject collapsing multi-value group entry into a single scalar string
        return None

    # Scalar attribute
    return _extract_projected_group_token(group_entry)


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
    Slots with only unapproved pending OOV export `attributes[code] = "MISSING"` and `groups[code] = None`.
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
    groups_out: dict[str, str | list[str | None] | dict[str, str | None] | None] = {}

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
                if any(x is not None and not isinstance(x, str) for x in v):
                    errs.append(f"Invalid element in group list for {k}: {v!r}")
                if isinstance(attr_val, list) and len(v) != len(attr_val):
                    errs.append(f"Multi-value group list length mismatch for '{k}': {len(v)} != {len(attr_val)}")
            elif isinstance(v, dict):
                if any(not isinstance(dk, str) or (dv is not None and not isinstance(dv, str)) for dk, dv in v.items()):
                    errs.append(f"Invalid key/value in group dict for {k}: {v!r}")
            else:
                errs.append(f"Unsupported group id type for {k}: {type(v).__name__}")
    return errs


def export_v4_predictions_jsonl(
    item_results: Iterable[dict[str, Any]],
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


def _compact_membership_entry(entry: Any) -> Any:
    if entry is None:
        return None
    if isinstance(entry, dict):
        if "items" in entry or "pending" in entry:
            out: dict[str, Any] = {
                "items": [_compact_membership_entry(x) for x in (entry.get("items") or [])],
            }
            if entry.get("pending"):
                out["pending"] = [_compact_membership_entry(x) for x in (entry.get("pending") or [])]
            return out
        return {
            "group_id": entry.get("groupId") or entry.get("group_id"),
            "group_code": entry.get("groupCode") or entry.get("group_code"),
            "alias_id": entry.get("aliasId") or entry.get("alias_id"),
            "status": entry.get("status") or ("pending" if entry.get("isPendingOov") else "active"),
            "is_pending_oov": bool(entry.get("isPendingOov", False)),
            "target_concept_id": entry.get("targetConceptId"),
            "scope_key": entry.get("scopeKey") or "",
            **({"value": entry["value"]} if "value" in entry else {}),
        }
    if isinstance(entry, list):
        return [_compact_membership_entry(x) for x in entry]
    return entry


def export_v4_group_index_from_sqlite(
    db_path: str | Path,
    *,
    profile_id: str,
    out_json_path: str | Path | None = None,
) -> dict[str, Any]:
    """Export release metadata, full group catalog (incl. 0-hit), and per-item memberships from ONE read snapshot."""
    db = Path(db_path).expanduser().resolve()
    if not db.is_file():
        raise FileNotFoundError(f"SQLite database not found: {db}")
    uri = f"{db.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("BEGIN")
        try:
            prof = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prof is None:
                raise KeyError(f"Profile '{profile_id}' not found in {db}")

            prof_cols = set(prof.keys())
            active_rel_id = prof["active_release_id"] if "active_release_id" in prof_cols else None

            release_meta: dict[str, Any] | None = None
            has_rel_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pi_v4_release'"
                ).fetchone()
                is not None
            )
            if has_rel_tbl:
                rel_row = (
                    conn.execute(
                        "SELECT * FROM pi_v4_release WHERE release_id = ?",
                        (active_rel_id,),
                    ).fetchone()
                    if active_rel_id
                    else conn.execute(
                        "SELECT * FROM pi_v4_release WHERE profile_id = ? ORDER BY created_at DESC LIMIT 1",
                        (profile_id,),
                    ).fetchone()
                )
                if rel_row is not None:
                    release_meta = {
                        "release_id": rel_row["release_id"],
                        "parent_release_id": rel_row["parent_release_id"],
                        "release_digest": rel_row["release_digest"],
                        "key_encoding_version": rel_row["key_encoding_version"],
                        "lexicon_version": rel_row["lexicon_version"],
                        "lexicon_manifest_sha256": rel_row["lexicon_manifest_sha256"],
                        "equivalence_table_sha256": rel_row["equivalence_table_sha256"],
                        "approved_batch_id": rel_row["approved_batch_id"],
                    }

            g_rows = conn.execute(
                """
                SELECT * FROM pi_attr_groups
                WHERE profile_id = ? AND status IN ('active', 'pending')
                ORDER BY attr_code ASC, scope_key ASC, group_code ASC, id ASC
                """,
                (profile_id,),
            ).fetchall()
            groups_catalog: list[dict[str, Any]] = []
            for r in g_rows:
                rkeys = set(r.keys())
                groups_catalog.append(
                    {
                        "group_id": str(r["id"]),
                        "group_code": str(r["group_code"]),
                        "attr_code": str(r["attr_code"]),
                        "scope_key": str(r["scope_key"] or ""),
                        "value_type": r["value_type"] if "value_type" in rkeys else None,
                        "target_concept_id": r["target_concept_id"] if "target_concept_id" in rkeys else None,
                        "canonical_name": str(r["canonical_name"]),
                        "status": str(r["status"]),
                        "hit_count": int(r["hit_count"]) if ("hit_count" in rkeys and r["hit_count"] is not None) else None,
                        "natural_key_json": r["natural_key_json"] if "natural_key_json" in rkeys else None,
                        "declared_in_release_id": r["declared_in_release_id"] if "declared_in_release_id" in rkeys else None,
                    }
                )

            item_rows = conn.execute(
                """
                SELECT * FROM pi_items
                WHERE profile_id = ?
                ORDER BY COALESCE(item_key, source_record_id, id) ASC
                """,
                (profile_id,),
            ).fetchall()
            memberships: list[dict[str, Any]] = []
            for r in item_rows:
                rkeys = set(r.keys())
                ikey = str(
                    (r["item_key"] if "item_key" in rkeys and r["item_key"] else None)
                    or r["source_record_id"]
                    or r["id"]
                )
                g_raw = json.loads(r["groups_json"] or "{}") if r["groups_json"] else {}
                compact_attrs = {
                    str(ac): _compact_membership_entry(gv)
                    for ac, gv in (g_raw.items() if isinstance(g_raw, dict) else ())
                }
                last_att = r["last_attempt_status"] if "last_attempt_status" in rkeys else r["status"]
                raw_st = str(r["status"] or "completed").lower()
                memberships.append(
                    {
                        "item_key": ikey,
                        "record_id": str(r["source_record_id"] or r["id"]),
                        "source_dataset": r["source_dataset"],
                        "item_status": "ok" if raw_st in ("completed", "ok") else "FAILED",
                        "last_attempt_status": last_att,
                        "routed_category": r["routed_category"] if "routed_category" in rkeys else None,
                        "canonical_brand": r["canonical_brand"] if "canonical_brand" in rkeys else None,
                        "attrs": compact_attrs,
                    }
                )
        finally:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass

    payload: dict[str, Any] = {
        "schema_version": "v4_group_index.v1",
        "profile_id": profile_id,
        "release": release_meta,
        "group_count": len(groups_catalog),
        "item_count": len(memberships),
        "groups": groups_catalog,
        "memberships": memberships,
    }
    if out_json_path is not None:
        out_p = Path(out_json_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload
