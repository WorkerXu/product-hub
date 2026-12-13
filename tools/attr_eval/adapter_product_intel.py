"""Read-only Product Hub adapter for attr-eval v3 (SQLite & V4 run results).

Key guarantees:
- Opens Product Hub SQLite strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`).
- Preserves raw item & attribute statuses verbatim (never rewrites `timeout` or `other` to `FAILED`).
- Preserves valid list and dict multi-value group shapes end-to-end without collapsing to null.
- For A10 ledger extraction, NEVER backfills recorded hitCount from actual membership counts:
  * If `pi_attr_groups` has a materialized `hit_count` column, reads it directly (preserving 0 and NULL)
    and independently reconstructs actual distinct item keys from `pi_item_observations JOIN pi_attr_aliases`.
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

SHARED_STYLE_ATTRS: frozenset[str] = frozenset(
    {"bag_style", "apparel_style", "shoe_style", "accessory_style", "jewelry_style"}
)


def is_legal_alias_group_scope(
    attr_code: str,
    alias_scope_key: str | None,
    group_scope_key: str | None,
    *,
    group_attr_code: str | None = None,
    obs_attr_code: str | None = None,
    obs_scope_key: str | None = None,
) -> bool:
    """Return True iff alias/observation scope_key legally resolves to group scope_key.

    Per M2 review ruling: brand-scoped aliases (`alias_scope_key != ""`) targeting a
    parentless shared style group (`group_scope_key == ""` and `attr_code in SHARED_STYLE_ATTRS`)
    are legal and must NOT be flagged as cross-domain errors.
    """
    g_attr = str(group_attr_code if group_attr_code is not None else attr_code).strip()
    a_attr = str(attr_code).strip()
    if not a_attr or a_attr != g_attr:
        return False
    if obs_attr_code is not None and str(obs_attr_code).strip() != a_attr:
        return False
    a_scope = "" if alias_scope_key is None else str(alias_scope_key).strip()
    g_scope = "" if group_scope_key is None else str(group_scope_key).strip()
    if obs_scope_key is not None and str(obs_scope_key).strip() != a_scope:
        return False
    if a_scope == g_scope:
        return True
    return bool(a_scope) and g_scope == "" and g_attr in SHARED_STYLE_ATTRS


def _open_ro_sqlite(db_path: str | Path) -> sqlite3.Connection:
    p = Path(db_path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(f"SQLite database not found: {p}")
    uri = f"{p.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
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


def _normalize_group_value_for_export(val: Any) -> str | list[str | None] | dict[str, str] | None:
    """Preserve valid scalar str, list[str|None], or dict[str,str] group shapes without turning into None."""
    if val is None:
        return None
    if isinstance(val, str):
        return val.strip() or None
    if isinstance(val, list):
        out: list[str | None] = []
        for elem in val:
            if elem is None:
                out.append(None)
            elif isinstance(elem, str):
                out.append(elem.strip() or None)
            elif isinstance(elem, dict):
                gid = elem.get("groupId") or elem.get("group_id") or elem.get("groupCode")
                out.append(str(gid).strip() if gid and str(gid).strip() else None)
            else:
                out.append(str(elem))
        return out
    if isinstance(val, dict):
        # Scalar wrapped object {"groupId": "..."}
        if any(k in val for k in ("groupId", "group_id", "groupCode")) and not any(
            k == "items" for k in val
        ):
            gid = val.get("groupId") or val.get("group_id") or val.get("groupCode")
            return str(gid).strip() if gid and str(gid).strip() else None
        # Wrapped list {"items": [{"value": ..., "groupId": ...}]}
        if "items" in val and isinstance(val["items"], list):
            pairs: dict[str, str] = {}
            for it in val["items"]:
                if isinstance(it, dict):
                    gid = it.get("groupId") or it.get("group_id") or it.get("groupCode")
                    v = it.get("value") or it.get("canonicalName") or it.get("rawValue")
                    if v is not None and gid and str(gid).strip():
                        pairs[str(v)] = str(gid).strip()
            return pairs if pairs else None
        # Direct {surface: group_id} mapping
        mapped: dict[str, str] = {}
        for k, v in val.items():
            if isinstance(v, str) and v.strip():
                mapped[str(k)] = v.strip()
            elif isinstance(v, dict):
                gid = v.get("groupId") or v.get("group_id") or v.get("groupCode")
                if gid and str(gid).strip():
                    mapped[str(k)] = str(gid).strip()
        return mapped if mapped else None
    return None


def _extract_group_ids_from_entry(entry: Any) -> set[str]:
    """Extract all referenced group IDs from one attribute entry inside `pi_items.groups_json`."""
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
        if "items" in entry and isinstance(entry["items"], list):
            for it in entry["items"]:
                gids.update(_extract_group_ids_from_entry(it))
        elif any(k in entry for k in ("groupId", "group_id", "groupCode")):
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
) -> str:
    # 1. Explicit route trace category (V4)
    route_trace = trace.get("route") if isinstance(trace, dict) else None
    if isinstance(route_trace, dict) and route_trace.get("category"):
        return str(route_trace["category"]).strip()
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
    if item_status == "FAILED":
        return "FAILED"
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

        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM pi_items {where} ORDER BY created_at ASC, rowid ASC",
            params,
        ).fetchall()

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

            category = _extract_category_from_pi_item(
                attrs_raw=attrs_raw,
                node_path=node_path if isinstance(node_path, list) else [],
                trace=trace if isinstance(trace, dict) else {},
                item_status=item_status,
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
                    elif st_low in ("missing", ""):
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
    """Read-only extraction of an A10 ledger snapshot from a Product Hub SQLite database.

    NEVER backfills recorded hit_count from the actual distinct-item calculation.
    """
    with closing(_open_ro_sqlite(db_path)) as conn:
        if not _table_exists(conn, "pi_attr_groups"):
            raise ValueError(f"Table 'pi_attr_groups' not found in {db_path}")

        group_cols = _table_columns(conn, "pi_attr_groups")
        has_materialized_hit = "hit_count" in group_cols
        has_obs = _table_exists(conn, "pi_item_observations")
        has_aliases = _table_exists(conn, "pi_attr_aliases")
        has_items = _table_exists(conn, "pi_items")
        alias_cols = _table_columns(conn, "pi_attr_aliases") if has_aliases else set()
        obs_cols = _table_columns(conn, "pi_item_observations") if has_obs else set()
        has_scope_check = "scope_key" in group_cols and "scope_key" in alias_cols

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

        group_by_gid = {str(r["id"]): r for r in group_rows}
        active_gids = set(group_by_gid.keys())
        cross_domain_by_gid: dict[str, set[str]] = defaultdict(set)

        if has_scope_check:
            al_where = "WHERE profile_id = ?" if profile_id else ""
            al_params = [profile_id] if profile_id else []
            for arow in conn.execute(f"SELECT * FROM pi_attr_aliases {al_where}", al_params).fetchall():
                gid = str(arow["group_id"])
                grow = group_by_gid.get(gid)
                if grow is None:
                    continue
                a_attr = str(arow["attr_code"]) if "attr_code" in alias_cols else str(grow["attr_code"])
                if not is_legal_alias_group_scope(
                    a_attr,
                    arow["scope_key"],
                    grow["scope_key"],
                    group_attr_code=str(grow["attr_code"]),
                ):
                    cross_domain_by_gid[gid].add(
                        f"alias:{arow['id']}(attr={a_attr},scope={arow['scope_key']!r})->group:{gid}(attr={grow['attr_code']},scope={grow['scope_key']!r})"
                    )

        # Reconstruct observations -> group_id -> set[item_key] (when tables exist)
        obs_items_by_gid: dict[str, set[str]] = defaultdict(set)
        if has_obs and has_aliases:
            obs_where = "WHERE o.profile_id = ?" if profile_id else ""
            obs_params = [profile_id] if profile_id else []
            sel_obs_attr = ", o.attr_code AS obs_attr_code" if "attr_code" in obs_cols else ""
            sel_obs_scope = ", o.scope_key AS obs_scope_key" if "scope_key" in obs_cols else ""
            sel_al_attr = ", a.attr_code AS alias_attr_code" if "attr_code" in alias_cols else ""
            sel_al_scope = ", a.scope_key AS alias_scope_key" if "scope_key" in alias_cols else ""
            o_rows = conn.execute(
                f"""
                SELECT a.id AS alias_id, a.group_id, o.item_key
                       {sel_obs_attr}{sel_obs_scope}{sel_al_attr}{sel_al_scope}
                FROM pi_item_observations o
                JOIN pi_attr_aliases a ON a.id = o.alias_id
                {obs_where}
                """,
                obs_params,
            ).fetchall()
            for row in o_rows:
                gid = str(row["group_id"])
                if has_scope_check:
                    grow = group_by_gid.get(gid)
                    if grow is not None:
                        a_attr = (
                            str(row["alias_attr_code"])
                            if "attr_code" in alias_cols
                            else str(grow["attr_code"])
                        )
                        if not is_legal_alias_group_scope(
                            a_attr,
                            row["alias_scope_key"],
                            grow["scope_key"],
                            group_attr_code=str(grow["attr_code"]),
                            obs_attr_code=row["obs_attr_code"] if "attr_code" in obs_cols else None,
                            obs_scope_key=row["obs_scope_key"] if "scope_key" in obs_cols else None,
                        ):
                            cross_domain_by_gid[gid].add(
                                f"obs({row['item_key']})->alias:{row['alias_id']}->group:{gid}"
                            )
                obs_items_by_gid[gid].add(str(row["item_key"]))

        # Reconstruct alias hit_count sums per group_id (for external ledger API read path)
        alias_hit_sum_by_gid: dict[str, int] = defaultdict(int)
        if has_aliases:
            al_where = "WHERE profile_id = ?" if profile_id else ""
            al_params = [profile_id] if profile_id else []
            a_rows = conn.execute(
                f"SELECT group_id, SUM(COALESCE(hit_count, 0)) AS total_hits FROM pi_attr_aliases {al_where} GROUP BY group_id",
                al_params,
            ).fetchall()
            for row in a_rows:
                alias_hit_sum_by_gid[str(row["group_id"])] = int(row["total_hits"] or 0)

        # Reconstruct active item memberships from pi_items.groups_json
        pi_items_by_gid: dict[str, set[str]] = defaultdict(set)
        if has_items:
            it_clauses = ["LOWER(COALESCE(status, 'completed')) IN ('completed', 'ok')"]
            it_params: list[Any] = []
            if profile_id:
                it_clauses.append("profile_id = ?")
                it_params.append(profile_id)
            i_rows = conn.execute(
                f"SELECT id, source_record_id, groups_json FROM pi_items WHERE {' AND '.join(it_clauses)}",
                it_params,
            ).fetchall()
            for row in i_rows:
                ikey = str(row["source_record_id"] or row["id"]).strip()
                gobj = _safe_json_loads(row["groups_json"], {})
                if isinstance(gobj, dict):
                    for gval in gobj.values():
                        for gid in _extract_group_ids_from_entry(gval):
                            pi_items_by_gid[gid].add(ikey)

        if has_materialized_hit:
            recorded_source = "pi_attr_groups.hit_count"
            if has_obs and has_aliases:
                actual_source = "pi_item_observations_join_aliases"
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
                            cross_domain_conflicts=tuple(sorted(cross_domain_by_gid.get(gid, set()))),
                        )
                    )
                else:
                    keys = sorted(actual_map.get(gid, set()))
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
                            cross_domain_conflicts=tuple(sorted(cross_domain_by_gid.get(gid, set()))),
                        )
                    )
            actual_only = sorted(gid for gid in actual_map.keys() if gid not in active_gids)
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
                        cross_domain_conflicts=tuple(sorted(cross_domain_by_gid.get(str(r["id"]), set()))),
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
                            cross_domain_conflicts=tuple(sorted(cross_domain_by_gid.get(gid, set()))),
                        )
                    )
                actual_only = sorted(gid for gid in pi_items_by_gid.keys() if gid not in active_gids)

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
                    **(
                        {"cross_domain_conflicts": list(g.cross_domain_conflicts)}
                        if g.cross_domain_conflicts
                        else {}
                    ),
                }
                for g in snapshot.groups
            ],
            "actual_only_group_ids": list(snapshot.actual_only_group_ids),
            "recorded_only_group_ids": list(snapshot.recorded_only_group_ids),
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
