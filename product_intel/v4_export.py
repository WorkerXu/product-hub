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


def export_v4_predictions_from_sqlite(
    db_path: str | Path,
    *,
    profile_id: str,
    out_path: str | Path,
    expected_record_ids: list[str] | None = None,
    multi_group_format: str = "list",
) -> list[dict[str, Any]]:
    """Re-export in original insert order, using the last accepted attempt for A11."""
    uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(pi_items)")}
        status = "COALESCE(last_attempt_status,status)" if "last_attempt_status" in columns else "status"
        rows = conn.execute(f"""SELECT source_record_id,routed_category,attributes_json,groups_json,
                                {status} AS attempt FROM pi_items WHERE profile_id=? ORDER BY rowid""",
                            (profile_id,))

        def results():
            for row in rows:
                failed = str(row["attempt"]).lower() in _EXPLICIT_FAILED_STATUSES
                yield dict(recordId=row["source_record_id"], status=row["attempt"],
                           category="FAILED" if failed else row["routed_category"],
                           attributes={} if failed else json.loads(row["attributes_json"] or "{}"),
                           groups={} if failed else json.loads(row["groups_json"] or "{}"))

        ordered = results()
        if expected_record_ids is not None:
            # Older writers inserted first failures before successes in each chunk.
            rank = {rid: n for n, rid in enumerate(expected_record_ids)}
            ordered = sorted(ordered, key=lambda item: rank.get(item["recordId"], len(rank)))
        return export_v4_predictions_jsonl(ordered, out_path, expected_record_ids=expected_record_ids,
                                           multi_group_format=multi_group_format)


def _resolve_category_lexicon_fallback(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    release_snapshot: dict[str, Any] | None,
) -> Any:
    """Lazy-load public lexicon only if an existing DB has category groups missing target_concept_id."""
    lex_dir_cand: str | None = None
    if isinstance(release_snapshot, dict):
        ld = release_snapshot.get("lexiconDir") or release_snapshot.get("lexicon_dir")
        if isinstance(ld, str) and ld.strip():
            lex_dir_cand = ld.strip()
    if not lex_dir_cand:
        try:
            row = conn.execute(
                """
                SELECT parse_config_json FROM pi_attributes
                WHERE profile_id = ? AND code = 'category'
                ORDER BY id ASC LIMIT 1
                """,
                (profile_id,),
            ).fetchone()
            if row is not None and row["parse_config_json"]:
                pcfg = json.loads(row["parse_config_json"])
                gcfg = ((pcfg.get("_v4Meta") or {}).get("globalConfig") or {}) if isinstance(pcfg, dict) else {}
                plp = gcfg.get("publicLexiconPath")
                if isinstance(plp, str) and plp.strip():
                    lex_dir_cand = plp.strip()
        except Exception:
            lex_dir_cand = None
    try:
        from product_intel.v4_lexicon import load_v4_public_lexicon

        return load_v4_public_lexicon(lex_dir_cand or "docs/attr-vocab/v3", verify_sha256=False)
    except Exception:
        return None


def _is_pending_group_row(status_raw: str, value_type: str | None) -> bool:
    st = str(status_raw or "").strip().lower()
    vt = str(value_type or "").strip().lower()
    return st == "pending" or vt in ("pending_raw", "pending_oov")


def export_v4_group_index_from_sqlite(
    db_path: str | Path,
    *,
    profile_id: str,
    out_json_path: str | Path | None = None,
    lexicon: Any = None,
) -> dict[str, Any]:
    """Export release metadata, full group catalog (incl. 0-hit), and flat per-element memberships from ONE read snapshot.

    Aligns strictly with `tools/attr_eval/schema.py:parse_group_index` and
    `tools/attr_eval/score.py:_validate_a12_materials`:
    - Unified `group_id == group_code` across predictions, group catalog, and memberships.
    - Closed `category` route anchor groups carry their lexicon `target_concept_id`.
    - OOV pending groups (`pending_raw` / `pending_oov`) always export `status="pending"`.
    - Every catalog entry and membership row carries `release_id`.
    - `memberships` is a flat list of `(item x attr x element)` rows; multi-value rows include `atom_index` and `surface`.
    """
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
            active_rel_id = str(prof["active_release_id"]).strip() if ("active_release_id" in prof_cols and prof["active_release_id"]) else None

            release_meta: dict[str, Any] | None = None
            release_snapshot: dict[str, Any] | None = None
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
                    raw_snap_str = rel_row["snapshot_json"] if "snapshot_json" in set(rel_row.keys()) else None
                    if isinstance(raw_snap_str, str) and raw_snap_str.strip():
                        try:
                            parsed_snap = json.loads(raw_snap_str)
                            if isinstance(parsed_snap, dict):
                                release_snapshot = parsed_snap
                        except Exception:
                            release_snapshot = None
                    eq_sha = rel_row["equivalence_table_sha256"]
                    has_external_eq = bool(
                        release_snapshot
                        and (
                            release_snapshot.get("equivalenceTablePath")
                            or (
                                eq_sha
                                and release_snapshot.get("equivalenceTableInlineSha256")
                                and eq_sha != release_snapshot.get("equivalenceTableInlineSha256")
                            )
                        )
                    )
                    release_meta = {
                        "release_id": rel_row["release_id"],
                        "parent_release_id": rel_row["parent_release_id"],
                        "release_digest": rel_row["release_digest"],
                        "key_encoding_version": rel_row["key_encoding_version"],
                        "lexicon_version": rel_row["lexicon_version"],
                        "vocab_version": rel_row["lexicon_version"],
                        "lexicon_manifest_sha256": rel_row["lexicon_manifest_sha256"],
                        "manifest_sha256": rel_row["lexicon_manifest_sha256"],
                        "equivalence_table_sha256": eq_sha,
                        **({"equivalence_sha256": eq_sha} if has_external_eq else {}),
                        **(
                            {"r6_5_rule_sha256": release_snapshot["r65RuleSha256"]}
                            if (release_snapshot and release_snapshot.get("r65RuleSha256"))
                            else {}
                        ),
                        "approved_batch_id": rel_row["approved_batch_id"],
                    }

            eff_release_id: str | None = (
                str(release_meta["release_id"]).strip()
                if (release_meta and release_meta.get("release_id"))
                else active_rel_id
            )

            g_rows = conn.execute(
                """
                SELECT * FROM pi_attr_groups
                WHERE profile_id = ? AND status IN ('active', 'pending')
                ORDER BY attr_code ASC, scope_key ASC, group_code ASC, id ASC
                """,
                (profile_id,),
            ).fetchall()

            # Check if any active category route group lacks target_concept_id (legacy DB fallback)
            eff_lex = lexicon
            if eff_lex is None and any(
                str(r["attr_code"]) == "category"
                and not (r["target_concept_id"] if "target_concept_id" in set(r.keys()) else None)
                for r in g_rows
            ):
                eff_lex = _resolve_category_lexicon_fallback(
                    conn, profile_id=profile_id, release_snapshot=release_snapshot
                )

            # Detect any legacy cross-attr duplicate group_code (e.g. non-M2 import_vocab=True)
            gcode_counts: dict[str, int] = {}
            for r in g_rows:
                gc = str(r["group_code"] or "").strip()
                if gc:
                    gcode_counts[gc] = gcode_counts.get(gc, 0) + 1

            groups_catalog: list[dict[str, Any]] = []
            catalog_by_phys_id: dict[str, dict[str, Any]] = {}
            catalog_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
            used_catalog_gids: set[str] = set()

            for r in g_rows:
                rkeys = set(r.keys())
                phys_gid = str(r["id"])
                gcode = str(r["group_code"] or "").strip()
                acode = str(r["attr_code"] or "").strip()
                skey = str(r["scope_key"] or "").strip()
                vtype = str(r["value_type"]).strip() if ("value_type" in rkeys and r["value_type"] is not None) else None
                target_cid = (
                    str(r["target_concept_id"]).strip()
                    if ("target_concept_id" in rkeys and r["target_concept_id"] is not None and str(r["target_concept_id"]).strip())
                    else None
                )
                canon = str(r["canonical_name"] or "")
                raw_st = str(r["status"] or "active").strip().lower()
                eff_status = "pending" if _is_pending_group_row(raw_st, vtype) else raw_st

                if acode == "category" and target_cid is None and eff_lex is not None:
                    chit = eff_lex.lookup("category", canon)
                    if chit.matched and chit.concept_id:
                        target_cid = chit.concept_id

                # Unified group_id = group_code (matches predictions.groups); fall back to physical id only on legacy collision
                if gcode and gcode_counts.get(gcode, 0) == 1 and gcode not in used_catalog_gids:
                    eff_gid = gcode
                elif gcode and gcode not in used_catalog_gids and (
                    ("natural_key_json" in rkeys and r["natural_key_json"])
                    or ("hit_count" in rkeys and int(r["hit_count"] or 0) > 0)
                ):
                    eff_gid = gcode
                else:
                    eff_gid = phys_gid
                used_catalog_gids.add(eff_gid)

                cat_entry: dict[str, Any] = {
                    "group_id": eff_gid,
                    "group_code": gcode,
                    "physical_group_id": phys_gid,
                    "attr_code": acode,
                    "scope_key": skey,
                    "value_type": vtype,
                    "target_concept_id": target_cid,
                    "canonical_name": canon,
                    "status": eff_status,
                    "release_id": eff_release_id,
                    "hit_count": int(r["hit_count"]) if ("hit_count" in rkeys and r["hit_count"] is not None) else None,
                    "natural_key_json": r["natural_key_json"] if "natural_key_json" in rkeys else None,
                    "declared_in_release_id": r["declared_in_release_id"] if "declared_in_release_id" in rkeys else None,
                }
                groups_catalog.append(cat_entry)
                catalog_by_phys_id[phys_gid] = cat_entry
                if gcode:
                    catalog_by_key[(acode, skey, gcode)] = cat_entry

            item_rows = conn.execute(
                """
                SELECT * FROM pi_items
                WHERE profile_id = ?
                ORDER BY COALESCE(item_key, source_record_id, id) ASC
                """,
                (profile_id,),
            ).fetchall()

            def _resolve_membership_target(acode: str, elem: Any) -> tuple[str, str, str, str, str | None] | None:
                if elem is None:
                    return None
                if isinstance(elem, str):
                    tok = elem.strip()
                    if not tok:
                        return None
                    cat = catalog_by_phys_id.get(tok)
                    if cat is not None:
                        return cat["group_id"], cat["group_code"], cat["scope_key"], cat["status"], None
                    return tok, tok, "", "active", None
                if not isinstance(elem, dict):
                    return None
                phys = str(elem.get("groupId") or elem.get("group_id") or "").strip()
                gc = str(elem.get("groupCode") or elem.get("group_code") or "").strip()
                sk = str(elem.get("scopeKey") or elem.get("scope_key") or "").strip()
                cat = catalog_by_phys_id.get(phys) if phys else None
                if cat is None and gc:
                    cat = catalog_by_key.get((acode, sk, gc))
                is_pend = _is_pending_group_dict(elem) or _is_pending_group_row(
                    str(elem.get("status") or ""),
                    str(elem.get("valueType") or elem.get("value_type") or ""),
                )
                if cat is not None:
                    eff_gid = cat["group_id"]
                    eff_gc = cat["group_code"]
                    eff_sk = cat["scope_key"]
                    eff_st = "pending" if (is_pend or cat["status"] == "pending") else cat["status"]
                else:
                    eff_gid = gc or phys
                    eff_gc = gc or eff_gid
                    eff_sk = sk
                    eff_st = "pending" if is_pend else (str(elem.get("status") or "active").strip().lower() or "active")
                if not eff_gid:
                    return None
                surf_v = elem.get("value")
                if surf_v is None:
                    surf_v = elem.get("rawAlias") or elem.get("raw_alias") or elem.get("canonicalName") or elem.get("canonical_name")
                surf_str = str(surf_v).strip() if surf_v is not None and str(surf_v).strip() else None
                return eff_gid, eff_gc, eff_sk, eff_st, surf_str

            memberships: list[dict[str, Any]] = []
            for r in item_rows:
                rkeys = set(r.keys())
                ikey = str(
                    (r["item_key"] if "item_key" in rkeys and r["item_key"] else None)
                    or r["source_record_id"]
                    or r["id"]
                ).strip()
                rec_id = str(r["source_record_id"] or r["id"]).strip()
                g_raw = json.loads(r["groups_json"] or "{}") if r["groups_json"] else {}
                a_raw = json.loads(r["attributes_json"] or "{}") if ("attributes_json" in rkeys and r["attributes_json"]) else {}
                if not isinstance(g_raw, dict):
                    continue
                if not isinstance(a_raw, dict):
                    a_raw = {}

                for acode_k in sorted(g_raw.keys()):
                    acode = str(acode_k)
                    gv = g_raw[acode_k]
                    if gv is None:
                        continue
                    slot_obj = a_raw.get(acode) if isinstance(a_raw.get(acode), dict) else {}
                    slot_vals = slot_obj.get("value") if isinstance(slot_obj.get("value"), list) else None

                    if isinstance(gv, list):
                        for atom_idx, elem in enumerate(gv):
                            res_m = _resolve_membership_target(acode, elem)
                            if res_m is None:
                                continue
                            egid, egc, esk, est, esurf = res_m
                            if esurf is None and slot_vals is not None and atom_idx < len(slot_vals):
                                sv = str(slot_vals[atom_idx] or "").strip()
                                if sv:
                                    esurf = sv
                            row_m: dict[str, Any] = {
                                "record_id": rec_id,
                                "item_key": ikey,
                                "attr_code": acode,
                                "group_id": egid,
                                "group_code": egc,
                                "scope_key": esk,
                                "status": est,
                                "release_id": eff_release_id,
                                "atom_index": atom_idx,
                            }
                            if esurf is not None:
                                row_m["surface"] = esurf
                            memberships.append(row_m)
                    elif isinstance(gv, dict) and ("items" in gv or "pending" in gv):
                        active_items = gv.get("items") if isinstance(gv.get("items"), list) else []
                        pending_items = gv.get("pending") if isinstance(gv.get("pending"), list) else []
                        for atom_idx, elem in enumerate(active_items):
                            res_m = _resolve_membership_target(acode, elem)
                            if res_m is None:
                                continue
                            egid, egc, esk, est, esurf = res_m
                            if esurf is None and slot_vals is not None and atom_idx < len(slot_vals):
                                sv = str(slot_vals[atom_idx] or "").strip()
                                if sv:
                                    esurf = sv
                            row_m = {
                                "record_id": rec_id,
                                "item_key": ikey,
                                "attr_code": acode,
                                "group_id": egid,
                                "group_code": egc,
                                "scope_key": esk,
                                "status": est,
                                "release_id": eff_release_id,
                                "atom_index": atom_idx,
                            }
                            if esurf is not None:
                                row_m["surface"] = esurf
                            memberships.append(row_m)
                        base_idx = len(active_items)
                        for p_off, elem in enumerate(pending_items):
                            res_m = _resolve_membership_target(acode, elem)
                            if res_m is None:
                                continue
                            egid, egc, esk, _est, esurf = res_m
                            row_m = {
                                "record_id": rec_id,
                                "item_key": ikey,
                                "attr_code": acode,
                                "group_id": egid,
                                "group_code": egc,
                                "scope_key": esk,
                                "status": "pending",
                                "release_id": eff_release_id,
                                "atom_index": base_idx + p_off,
                            }
                            if esurf is not None:
                                row_m["surface"] = esurf
                            memberships.append(row_m)
                    else:
                        # Scalar attribute: omit `atom_index` and `surface` so A12 `_match_case_memberships` matches cleanly
                        res_m = _resolve_membership_target(acode, gv)
                        if res_m is None:
                            continue
                        egid, egc, esk, est, _esurf = res_m
                        memberships.append(
                            {
                                "record_id": rec_id,
                                "item_key": ikey,
                                "attr_code": acode,
                                "group_id": egid,
                                "group_code": egc,
                                "scope_key": esk,
                                "status": est,
                                "release_id": eff_release_id,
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
        "item_count": len(item_rows),
        "membership_count": len(memberships),
        "groups": groups_catalog,
        "memberships": memberships,
    }
    if out_json_path is not None:
        out_p = Path(out_json_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload
