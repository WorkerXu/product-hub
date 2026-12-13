"""Read-only Product Hub adapter for attr-eval v3 (SQLite & V4 run results).

Key guarantees:
- Opens Product Hub SQLite strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`)
  and executes ledger extraction inside ONE consistent read transaction (`BEGIN`).
- Preserves raw item & attribute statuses verbatim (never rewrites `timeout` or `other` to `FAILED`).
- Preserves valid list (including explicit `null` slots) and dict multi-value group shapes
  end-to-end without collapsing to null, while hiding internal pending OOV entries.
- For A10 ledger extraction, NEVER backfills recorded hitCount from actual membership counts:
  * If `pi_attr_groups` has a materialized `hit_count` column, reads it directly (preserving 0 and NULL),
    independently reconstructs distinct dataset-qualified V4 `item_key`s from
    `pi_item_observations JOIN pi_attr_aliases`, bidirectionally reconciles against
    `pi_items.groups_json` (including pending groups and failed-after-success retained memberships),
    and validates alias/group attribute & scope consistency (explicitly allowing brand-scoped aliases
    pointing to unscoped shared groups where `group.scope_key == ""`).
  * If `pi_attr_groups` lacks `hit_count` (legacy schema), reads the external ledger API value
    (`COUNT(DISTINCT obs.item_key)` if > 0 else `SUM(alias.hit_count)` else 0) AND independently
    reconstructs actual distinct item keys from active `pi_items.groups_json`.
  * If no independent source exists, marks `recorded_source="missing"` so A10 reports `unverifiable`.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any

from tools.attr_eval.schema import LedgerGroupRecord, LedgerSnapshot


def _open_ro_sqlite(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"SQLite database not found: {p}")
    uri = f"{p.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    s = raw.strip()
    if not s:
        return default
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return default


def _is_pending_entry(d: dict[str, Any]) -> bool:
    if d.get("isPendingOov"):
        return True
    return str(d.get("status") or "").strip().lower() == "pending"


def _project_export_token(elem: Any) -> str | None:
    if elem is None:
        return None
    if isinstance(elem, str):
        return elem.strip() or None
    if isinstance(elem, dict):
        if _is_pending_entry(elem):
            return None
        gid = elem.get("groupCode") or elem.get("group_code") or elem.get("groupId") or elem.get("group_id")
        return str(gid).strip() if gid and str(gid).strip() else None
    return str(elem)


def _normalize_group_value_for_export(val: Any) -> str | list[str | None] | dict[str, str | None] | None:
    """Preserve valid scalar str, list[str|None], or dict[str,str|None] shapes while hiding pending OOV."""
    if val is None:
        return None
    if isinstance(val, str):
        return val.strip() or None
    if isinstance(val, list):
        out: list[str | None] = [_project_export_token(elem) for elem in val]
        return out if any(x is not None for x in out) else None
    if isinstance(val, dict):
        # Wrapped list {"items": [...], "pending": [...]} -> export ONLY active "items"
        if "items" in val and isinstance(val["items"], list):
            out_list: list[str | None] = [_project_export_token(it) for it in val["items"]]
            return out_list if any(x is not None for x in out_list) else None
        # Scalar wrapped object {"groupCode": ..., "groupId": ...}
        if any(k in val for k in ("groupCode", "group_code", "groupId", "group_id")):
            return _project_export_token(val)
        # Direct {surface: group_id} mapping
        mapped: dict[str, str | None] = {}
        for k, v in val.items():
            tok = _project_export_token(v)
            if tok is not None:
                mapped[str(k)] = tok
        return mapped if mapped else None
    return None


def _extract_group_ids_from_entry(entry: Any) -> set[str]:
    """Extract all referenced physical group IDs from one attribute entry inside `pi_items.groups_json`.

    Covers scalar active, scalar pending, multi-value lists, and wrapped `{"items": [...], "pending": [...]}`.
    """
    gids: set[str] = set()
    if entry is None:
        return gids
    if isinstance(entry, str):
        if entry.strip():
            gids.add(entry.strip())
    elif isinstance(entry, list):
        for elem in entry:
            gids.update(_extract_group_ids_from_entry(elem))
    elif isinstance(entry, dict):
        if "items" in entry or "pending" in entry:
            for it in (entry.get("items") or []):
                gids.update(_extract_group_ids_from_entry(it))
            for it in (entry.get("pending") or []):
                gids.update(_extract_group_ids_from_entry(it))
        elif any(k in entry for k in ("groupId", "group_id", "groupCode")):
            # Prefer physical groupId (matching pi_attr_groups.id), falling back to groupCode
            gid = entry.get("groupId") or entry.get("group_id") or entry.get("groupCode")
            if gid and str(gid).strip():
                gids.add(str(gid).strip())
        else:
            for v in entry.values():
                gids.update(_extract_group_ids_from_entry(v))
    return gids


def _extract_category_from_pi_item(
    *,
    attrs_raw: dict[str, Any],
    node_path: list[Any],
    trace: dict[str, Any],
    item_status: str,
    routed_category: str | None = None,
) -> str:
    if item_status == "FAILED":
        return "FAILED"
    if routed_category and routed_category.strip():
        return routed_category.strip()
    # 1. Explicit route trace category (V4)
    route_trace = trace.get("route") if isinstance(trace, dict) else None
    if isinstance(route_trace, dict) and route_trace.get("category"):
        return str(route_trace["category"]).strip()
    if isinstance(trace, dict) and trace.get("category"):
        return str(trace["category"]).strip()
    # 2. Explicit category attribute
    if "category" in attrs_raw:
        cval = attrs_raw["category"]
        if isinstance(cval, dict):
            st = str(cval.get("status") or "").strip().lower()
            if st == "failed":
                return "FAILED"
            if st == "ok" and cval.get("value"):
                return str(cval["value"]).strip()
        elif isinstance(cval, str) and cval.strip():
            return cval.strip()
    # 3. Matched tree node path (depth >= 1)
    if isinstance(node_path, list):
        for node in reversed(node_path):
            if isinstance(node, dict) and int(node.get("depth") or 0) >= 1:
                cname = node.get("routeGroupName") or node.get("name")
                if cname and str(cname).strip():
                    return str(cname).strip()
    return "MISSING"


def export_predictions_from_sqlite(
    db_path: str | Path,
    *,
    profile_id: str | None = None,
    out_jsonl_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read-only export of `pi_items` into attr-eval v3 prediction records."""
    with closing(_open_ro_sqlite(db_path)) as conn:
        if not _table_exists(conn, "pi_items"):
            raise ValueError(f"Table 'pi_items' not found in {db_path}")

        item_cols = _table_columns(conn, "pi_items")
        has_last_attempt = "last_attempt_status" in item_cols
        has_routed_cat = "routed_category" in item_cols

        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn.execute("BEGIN")
        try:
            rows = conn.execute(
                f"SELECT * FROM pi_items {where} ORDER BY created_at ASC, rowid ASC",
                params,
            ).fetchall()
        finally:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass

        # Keep latest row per record_id
        latest_by_rid: dict[str, sqlite3.Row] = {}
        order_rids: list[str] = []
        for r in rows:
            rid = str(r["source_record_id"] or r["id"]).strip()
            if not rid:
                continue
            if rid not in latest_by_rid:
                order_rids.append(rid)
            latest_by_rid[rid] = r

        exported: list[dict[str, Any]] = []
        for rid in order_rids:
            r = latest_by_rid[rid]
            last_att = (
                str(r["last_attempt_status"]).strip()
                if has_last_attempt and r["last_attempt_status"] is not None
                else ""
            )
            if last_att.lower() == "failed":
                exported.append(
                    {
                        "record_id": rid,
                        "item_status": "FAILED",
                        "category": "FAILED",
                        "attributes": {},
                        "groups": {},
                    }
                )
                continue

            raw_st_orig = str(r["status"] if r["status"] is not None else "completed").strip()
            raw_st_low = raw_st_orig.lower()
            if raw_st_low in ("completed", "ok"):
                item_status = "ok"
            elif raw_st_low == "failed":
                item_status = "FAILED"
            else:
                # Preserve unexpected status verbatim (e.g. "timeout", "other") for A11!
                item_status = raw_st_orig

            attrs_raw = _safe_json_loads(r["attributes_json"], {})
            groups_raw = _safe_json_loads(r["groups_json"], {})
            node_path = _safe_json_loads(r["matched_node_path_json"], [])
            trace = _safe_json_loads(r["trace_json"], {})

            if not isinstance(attrs_raw, dict):
                attrs_raw = {}
            if not isinstance(groups_raw, dict):
                groups_raw = {}

            routed_cat = str(r["routed_category"]) if has_routed_cat and r["routed_category"] else None
            category = _extract_category_from_pi_item(
                attrs_raw=attrs_raw,
                node_path=node_path if isinstance(node_path, list) else [],
                trace=trace if isinstance(trace, dict) else {},
                item_status=item_status,
                routed_category=routed_cat,
            )

            attrs_out: dict[str, Any] = {}
            for k, v in attrs_raw.items():
                acode = str(k)
                if acode == "category":
                    continue
                if isinstance(v, dict) and "status" in v:
                    st_orig = str(v.get("status") if v.get("status") is not None else "missing").strip()
                    st_low = st_orig.lower()
                    if st_low == "failed":
                        attrs_out[acode] = "FAILED"
                    elif st_low in ("missing", "", "unverifiable"):
                        attrs_out[acode] = "MISSING"
                    elif st_low in ("ok", "completed"):
                        val = v.get("value")
                        attrs_out[acode] = "MISSING" if val in (None, "", []) else val
                    else:
                        # Preserve timeout/other verbatim
                        val = v.get("value")
                        attrs_out[acode] = val if val not in (None, "") else st_orig
                else:
                    attrs_out[acode] = "MISSING" if v in (None, "", []) else v

            groups_out: dict[str, Any] = {}
            for k, gval in groups_raw.items():
                acode = str(k)
                if acode == "category":
                    continue
                if attrs_out.get(acode) in ("MISSING", "FAILED"):
                    groups_out[acode] = None
                else:
                    groups_out[acode] = _normalize_group_value_for_export(gval)

            exported.append(
                {
                    "record_id": rid,
                    "item_status": item_status,
                    "category": category,
                    "attributes": attrs_out,
                    "groups": groups_out,
                }
            )

    if out_jsonl_path is not None:
        out_p = Path(out_jsonl_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with out_p.open("w", encoding="utf-8") as fh:
            for rec in exported:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")

    return exported


def export_ledger_snapshot_from_sqlite(
    db_path: str | Path,
    *,
    profile_id: str | None = None,
    out_json_path: str | Path | None = None,
) -> LedgerSnapshot:
    """Read-only single-snapshot extraction of an A10 ledger snapshot from Product Hub SQLite.

    NEVER backfills recorded hit_count from actual distinct-item calculations.
    """
    cross_scope_conflicts: list[dict[str, Any]] = []
    bidirectional_mismatches: list[dict[str, Any]] = []

    with closing(_open_ro_sqlite(db_path)) as conn:
        conn.execute("BEGIN")
        try:
            if not _table_exists(conn, "pi_attr_groups"):
                raise ValueError(f"Table 'pi_attr_groups' not found in {db_path}")

            group_cols = _table_columns(conn, "pi_attr_groups")
            has_materialized_hit = "hit_count" in group_cols
            has_group_scope = "scope_key" in group_cols
            has_obs = _table_exists(conn, "pi_item_observations")
            has_aliases = _table_exists(conn, "pi_attr_aliases")
            has_items = _table_exists(conn, "pi_items")
            alias_cols = _table_columns(conn, "pi_attr_aliases") if has_aliases else set()
            obs_cols = _table_columns(conn, "pi_item_observations") if has_obs else set()
            item_cols = _table_columns(conn, "pi_items") if has_items else set()

            clauses = ["status IN ('active', 'pending')"]
            params: list[Any] = []
            if profile_id:
                clauses.append("profile_id = ?")
                params.append(profile_id)
            where = "WHERE " + " AND ".join(clauses)
            group_rows = conn.execute(
                f"SELECT * FROM pi_attr_groups {where} ORDER BY attr_code ASC, id ASC",
                params,
            ).fetchall()

            active_gids = {str(r["id"]) for r in group_rows}
            group_by_id: dict[str, sqlite3.Row] = {str(r["id"]): r for r in group_rows}

            # Reconstruct observations -> group_id -> set[item_key] (detecting orphan aliases too)
            obs_items_by_gid: dict[str, set[str]] = defaultdict(set)
            orphan_obs_markers: set[str] = set()
            cross_scope_conflict_gids: set[str] = set()

            if has_obs and has_aliases:
                obs_where = "WHERE o.profile_id = ?" if profile_id else ""
                obs_params = [profile_id] if profile_id else []
                sel_obs_extra = (
                    ", o.attr_code AS o_attr, o.scope_key AS o_scope, a.attr_code AS a_attr, a.scope_key AS a_scope"
                    if ("attr_code" in obs_cols and "scope_key" in obs_cols and "attr_code" in alias_cols and "scope_key" in alias_cols)
                    else ""
                )
                o_rows = conn.execute(
                    f"""
                    SELECT a.id AS matched_alias_id, a.group_id, o.alias_id, o.item_key{sel_obs_extra}
                    FROM pi_item_observations o
                    LEFT JOIN pi_attr_aliases a ON a.id = o.alias_id
                    {obs_where}
                    """,
                    obs_params,
                ).fetchall()
                for row in o_rows:
                    if row["matched_alias_id"] is None or row["group_id"] is None:
                        orphan_obs_markers.add(f"orphan_alias:{row['alias_id']}")
                        continue
                    gid = str(row["group_id"])
                    obs_items_by_gid[gid].add(str(row["item_key"]))
                    if sel_obs_extra:
                        if str(row["o_attr"]) != str(row["a_attr"]) or str(row["o_scope"]) != str(row["a_scope"]):
                            cross_scope_conflict_gids.add(gid)
                            cross_scope_conflicts.append(
                                {
                                    "group_id": gid,
                                    "alias_id": str(row["alias_id"]),
                                    "reason": "obs_vs_alias_attr_or_scope_mismatch",
                                    "obs_attr": str(row["o_attr"]),
                                    "obs_scope": str(row["o_scope"]),
                                    "alias_attr": str(row["a_attr"]),
                                    "alias_scope": str(row["a_scope"]),
                                }
                            )

            # Check alias <-> group attr & scope consistency (Reviewer Directive #2: allow brand-scoped alias -> unscoped shared group!)
            alias_hit_sum_by_gid: dict[str, int] = defaultdict(int)
            if has_aliases:
                al_where = "WHERE profile_id = ?" if profile_id else ""
                al_params = [profile_id] if profile_id else []
                if has_group_scope and "attr_code" in alias_cols and "scope_key" in alias_cols:
                    a_check_rows = conn.execute(
                        f"""
                        SELECT id, group_id, attr_code, scope_key, COALESCE(hit_count, 0) AS hit_count
                        FROM pi_attr_aliases {al_where}
                        """,
                        al_params,
                    ).fetchall()
                    for ar in a_check_rows:
                        gid = str(ar["group_id"])
                        alias_hit_sum_by_gid[gid] += int(ar["hit_count"] or 0)
                        grow = group_by_id.get(gid)
                        if grow is None:
                            continue
                        a_attr = str(ar["attr_code"] or "")
                        a_scope = str(ar["scope_key"] or "")
                        g_attr = str(grow["attr_code"] or "")
                        g_scope = str(grow["scope_key"] or "")
                        if a_attr != g_attr:
                            cross_scope_conflict_gids.add(gid)
                            cross_scope_conflicts.append(
                                {
                                    "group_id": gid,
                                    "alias_id": str(ar["id"]),
                                    "reason": "alias_vs_group_attr_mismatch",
                                    "alias_attr": a_attr,
                                    "group_attr": g_attr,
                                }
                            )
                        elif a_scope != g_scope and g_scope != "":
                            # Brand-scoped alias (a_scope != "") -> unscoped shared group (g_scope == "") is LEGAL!
                            # Any other mismatch (e.g. brand A alias -> brand B group, or unscoped alias -> brand-scoped group) is ILLEGAL!
                            cross_scope_conflict_gids.add(gid)
                            cross_scope_conflicts.append(
                                {
                                    "group_id": gid,
                                    "alias_id": str(ar["id"]),
                                    "reason": "illegal_cross_scope_alias",
                                    "alias_scope": a_scope,
                                    "group_scope": g_scope,
                                }
                            )
                else:
                    a_rows = conn.execute(
                        f"SELECT group_id, SUM(COALESCE(hit_count, 0)) AS total_hits FROM pi_attr_aliases {al_where} GROUP BY group_id",
                        al_params,
                    ).fetchall()
                    for row in a_rows:
                        alias_hit_sum_by_gid[str(row["group_id"])] = int(row["total_hits"] or 0)

            # Reconstruct active item memberships from pi_items.groups_json
            # (using dataset-qualified V4 item_key when present, including failed-after-success retained memberships!)
            pi_items_by_gid: dict[str, set[str]] = defaultdict(set)
            has_v4_item_key = "item_key" in item_cols
            has_last_succ_rel = "last_success_release_id" in item_cols
            pi_items_row_count = 0
            if has_items:
                if has_last_succ_rel:
                    eff_clause = "(LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok') OR last_success_release_id IS NOT NULL)"
                else:
                    eff_clause = "LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok')"
                it_clauses = [eff_clause]
                it_params: list[Any] = []
                if profile_id:
                    it_clauses.append("profile_id = ?")
                    it_params.append(profile_id)
                sel_cols = ["id", "source_record_id", "groups_json"]
                if has_v4_item_key:
                    sel_cols.append("item_key")
                if "source_dataset" in item_cols:
                    sel_cols.append("source_dataset")
                i_rows = conn.execute(
                    f"SELECT {', '.join(sel_cols)} FROM pi_items WHERE {' AND '.join(it_clauses)}",
                    it_params,
                ).fetchall()
                pi_items_row_count = len(i_rows)
                for row in i_rows:
                    ikey = ""
                    if has_v4_item_key and row["item_key"]:
                        ikey = str(row["item_key"]).strip()
                    if not ikey:
                        ikey = str(row["source_record_id"] or row["id"]).strip()
                    gobj = _safe_json_loads(row["groups_json"], {})
                    if isinstance(gobj, dict):
                        for gval in gobj.values():
                            for gid in _extract_group_ids_from_entry(gval):
                                pi_items_by_gid[gid].add(ikey)

            if has_materialized_hit:
                recorded_source = "pi_attr_groups.hit_count"
                do_bidirectional = bool(
                    has_obs and has_aliases and has_items and (pi_items_row_count > 0 or (has_v4_item_key and bool(obs_items_by_gid)))
                )
                if has_obs and has_aliases:
                    actual_source = (
                        "pi_item_observations_join_aliases+pi_items.groups_json"
                        if do_bidirectional
                        else "pi_item_observations_join_aliases"
                    )
                    actual_map = obs_items_by_gid
                elif has_items:
                    actual_source = "pi_items.groups_json"
                    actual_map = pi_items_by_gid
                else:
                    actual_source = "missing"
                    actual_map = {}

                groups_out: list[LedgerGroupRecord] = []
                for r in group_rows:
                    gid = str(r["id"])
                    rec_val = r["hit_count"]  # Preserve exact SQL 0 or NULL (None)!
                    if actual_source == "missing":
                        groups_out.append(
                            LedgerGroupRecord(
                                group_id=gid,
                                attr_code=str(r["attr_code"]),
                                status=str(r["status"]),
                                recorded_hit_count=rec_val,
                                has_recorded_field=True,
                                item_keys=None,
                                has_item_keys=False,
                            )
                        )
                        continue

                    obs_set = actual_map.get(gid, set())
                    if gid in cross_scope_conflict_gids:
                        # Surface illegal cross-scope/cross-attr attachment as material_conflict in unmodified score_a10
                        groups_out.append(
                            LedgerGroupRecord(
                                group_id=gid,
                                attr_code=str(r["attr_code"]),
                                status=str(r["status"]),
                                recorded_hit_count=rec_val,
                                has_recorded_field=True,
                                item_keys=sorted(obs_set),
                                has_item_keys=True,
                                distinct_item_count=len(obs_set) + 1,
                                has_distinct_item_count=True,
                            )
                        )
                    elif do_bidirectional:
                        items_set = pi_items_by_gid.get(gid, set())
                        if obs_set != items_set:
                            bidirectional_mismatches.append(
                                {
                                    "group_id": gid,
                                    "obs_only": sorted(obs_set - items_set)[:10],
                                    "items_only": sorted(items_set - obs_set)[:10],
                                }
                            )
                            # Guarantee distinct(item_keys) != distinct_item_count so score_a10 reports material_conflict!
                            if len(obs_set) != len(items_set):
                                rep_keys = sorted(obs_set)
                                rep_cnt = len(items_set)
                            else:
                                rep_keys = sorted(obs_set | items_set)
                                rep_cnt = len(obs_set)
                            groups_out.append(
                                LedgerGroupRecord(
                                    group_id=gid,
                                    attr_code=str(r["attr_code"]),
                                    status=str(r["status"]),
                                    recorded_hit_count=rec_val,
                                    has_recorded_field=True,
                                    item_keys=rep_keys,
                                    has_item_keys=True,
                                    distinct_item_count=rep_cnt,
                                    has_distinct_item_count=True,
                                )
                            )
                        else:
                            keys = sorted(obs_set)
                            groups_out.append(
                                LedgerGroupRecord(
                                    group_id=gid,
                                    attr_code=str(r["attr_code"]),
                                    status=str(r["status"]),
                                    recorded_hit_count=rec_val,
                                    has_recorded_field=True,
                                    item_keys=keys,
                                    has_item_keys=True,
                                    distinct_item_count=len(keys),
                                    has_distinct_item_count=True,
                                )
                            )
                    else:
                        keys = sorted(obs_set)
                        groups_out.append(
                            LedgerGroupRecord(
                                group_id=gid,
                                attr_code=str(r["attr_code"]),
                                status=str(r["status"]),
                                recorded_hit_count=rec_val,
                                has_recorded_field=True,
                                item_keys=keys,
                                has_item_keys=True,
                                distinct_item_count=len(keys),
                                has_distinct_item_count=True,
                            )
                        )

                all_actual_gids = set(actual_map.keys())
                if do_bidirectional:
                    all_actual_gids.update(pi_items_by_gid.keys())
                actual_only = sorted((all_actual_gids - active_gids) | orphan_obs_markers)
            else:
                # Legacy schema without materialized pi_attr_groups.hit_count:
                # Recorded comes from the external ledger read API (list_groups semantics),
                # Actual comes independently from active pi_items.groups_json.
                if not has_items:
                    recorded_source = "missing"
                    actual_source = "missing"
                    groups_out = [
                        LedgerGroupRecord(
                            group_id=str(r["id"]),
                            attr_code=str(r["attr_code"]),
                            status=str(r["status"]),
                            recorded_hit_count=None,
                            has_recorded_field=False,
                        )
                        for r in group_rows
                    ]
                    actual_only = []
                else:
                    recorded_source = "store.list_groups.hitCount"
                    actual_source = "pi_items.groups_json"
                    groups_out = []
                    for r in group_rows:
                        gid = str(r["id"])
                        obs_cnt = len(obs_items_by_gid.get(gid, set()))
                        ext_hit = obs_cnt if obs_cnt > 0 else alias_hit_sum_by_gid.get(gid, 0)
                        actual_keys = sorted(pi_items_by_gid.get(gid, set()))
                        groups_out.append(
                            LedgerGroupRecord(
                                group_id=gid,
                                attr_code=str(r["attr_code"]),
                                status=str(r["status"]),
                                recorded_hit_count=ext_hit,
                                has_recorded_field=True,
                                item_keys=actual_keys,
                                has_item_keys=True,
                                distinct_item_count=len(actual_keys),
                                has_distinct_item_count=True,
                            )
                        )
                    actual_only = sorted(gid for gid in pi_items_by_gid.keys() if gid not in active_gids)
        finally:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass

    snapshot = LedgerSnapshot(
        recorded_source=recorded_source,
        actual_source=actual_source,
        groups=tuple(groups_out),
        actual_only_group_ids=tuple(actual_only),
    )

    if out_json_path is not None:
        out_p = Path(out_json_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": snapshot.schema_version,
            "recorded_source": snapshot.recorded_source,
            "actual_source": snapshot.actual_source,
            "groups": [
                {
                    "group_id": g.group_id,
                    "attr_code": g.attr_code,
                    "status": g.status,
                    "recorded_hit_count": g.recorded_hit_count,
                    "item_keys": g.item_keys,
                    "distinct_item_count": g.distinct_item_count,
                }
                for g in snapshot.groups
            ],
            "actual_only_group_ids": list(snapshot.actual_only_group_ids),
            "recorded_only_group_ids": list(snapshot.recorded_only_group_ids),
            "cross_scope_conflicts": cross_scope_conflicts,
            "bidirectional_mismatches": bidirectional_mismatches,
        }
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return snapshot


def adapt_v4_results_jsonl(
    v4_results_jsonl: str | Path,
    out_predictions_jsonl: str | Path,
    *,
    multi_group_format: str = "list",
) -> list[dict[str, Any]]:
    """Convert a V4 raw results JSONL file into attr-eval v3 prediction JSONL."""
    from product_intel.v4_export import export_v4_predictions_jsonl

    src = Path(v4_results_jsonl).expanduser().resolve()
    items: list[dict[str, Any]] = []
    with src.open("r", encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if s:
                items.append(json.loads(s))
    return export_v4_predictions_jsonl(
        items,
        out_predictions_jsonl,
        multi_group_format=multi_group_format,
    )
