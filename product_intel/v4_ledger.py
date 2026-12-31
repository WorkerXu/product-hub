"""V4 M2 chunked SQLite set-diff membership ledger (CPU-only, ≤ 32 items/chunk).

Implements M2 design §§3 & 5 and reviewer directives:
- Single write entrypoint shared by single-record, batch, offline eval, and dry-run
  (when `persist_result=False`, grouping runs identically with zero DB writes).
- Each chunk (≤ 32 items) executes inside ONE SQLite connection with `BEGIN IMMEDIATE`.
- Reads old deduplicated group IDs strictly from `pi_items.groups_json` (including pending
  groups) and old alias observations from `pi_item_observations` (WITHOUT ROWID).
- Computes per-item set diffs for aliases AND deduplicated groups separately so two aliases
  in the same group increment each alias by +1 and the group by ONLY +1.
- Failed-after-success preserves prior effective `attributes_json`, `groups_json`,
  `pi_item_observations`, and `hit_count`s, updating ONLY `last_attempt_status='failed'`,
  `last_attempt_error`, and `last_attempt_at`.
- Retains release-declared 0-hit groups (`declared_in_release_id IS NOT NULL`) while
  removing unreferenced dynamic 0-hit groups (`declared_in_release_id IS NULL`).
- Maintains `pi_v4_group_totals(profile_id, attr_code, status) -> group_count` atomically.
- Compacts `trace_json` in batch mode while keeping full `bound_fields_json` and
  `oov_evidences_json` lossless for recomputation.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
import sqlite3
import time
from typing import Any, Callable, Mapping
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.store import ProductIntelStore, alias_differs_from_canon
from product_intel.v4_m2_release import CompiledM2Release
from product_intel import v4_checkpoint
from product_intel.v4_jobs import Conflict, encode


DEFAULT_MAX_CHUNK_SIZE = 32


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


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
    except Exception:
        return default


def build_v4_item_key(
    *,
    source_dataset: str | None,
    source_record_id: str | None,
    content_hash: str,
) -> str:
    """Build deterministic dataset-qualified V4 item key (or manual content key)."""
    rid = str(source_record_id or "").strip()
    if rid:
        ds = str(source_dataset or "").strip() or "default"
        return f"{ds}:{rid}"
    ch = str(content_hash or "").strip()
    if not ch:
        ch = uuid.uuid4().hex
    return f"manual:{ch}"


def _iter_group_entry_dicts(groups_obj: Any) -> list[dict[str, Any]]:
    """Flatten all mutable group entry dicts from a V4 `groups` mapping (active + pending)."""
    out: list[dict[str, Any]] = []
    if not isinstance(groups_obj, Mapping):
        return out
    for val in groups_obj.values():
        if val is None:
            continue
        if isinstance(val, dict):
            if "items" in val or "pending" in val:
                for sub in (val.get("items") or []):
                    if isinstance(sub, dict) and sub.get("groupCode"):
                        out.append(sub)
                for sub in (val.get("pending") or []):
                    if isinstance(sub, dict) and sub.get("groupCode"):
                        out.append(sub)
            elif val.get("groupCode"):
                out.append(val)
        elif isinstance(val, list):
            for sub in val:
                if isinstance(sub, dict) and sub.get("groupCode"):
                    out.append(sub)
    return out


def extract_persisted_group_ids(groups_obj: Any) -> set[str]:
    """Extract all deduplicated physical `groupId`s from a persisted `pi_items.groups_json` object."""
    gids: set[str] = set()
    if not isinstance(groups_obj, Mapping):
        return gids

    def _collect(val: Any) -> None:
        if val is None:
            return
        if isinstance(val, dict):
            if "items" in val or "pending" in val:
                for sub in (val.get("items") or []):
                    _collect(sub)
                for sub in (val.get("pending") or []):
                    _collect(sub)
            else:
                gid = val.get("groupId") or val.get("group_id")
                if gid and str(gid).strip():
                    gids.add(str(gid).strip())
        elif isinstance(val, list):
            for sub in val:
                _collect(sub)

    for v in groups_obj.values():
        _collect(v)
    return gids


def build_compact_batch_trace(item_result: Mapping[str, Any]) -> dict[str, Any]:
    """Build minimal diagnostic trace_json for batch writes (source fields & OOV live in dedicated columns)."""
    raw_trace = item_result.get("trace") or {}
    route = raw_trace.get("route") if isinstance(raw_trace, Mapping) else {}
    extract = raw_trace.get("extract") if isinstance(raw_trace, Mapping) else {}
    warnings = extract.get("auditWarnings") if isinstance(extract, Mapping) else None
    compact: dict[str, Any] = {
        "engine": "v4",
        "routeMethod": (route or {}).get("method") or raw_trace.get("routeMethod"),
        "category": item_result.get("category"),
        "calls": raw_trace.get("calls") or item_result.get("calls") or {},
        "m2ReleaseId": item_result.get("m2ReleaseId"),
        "m2RuleFilledAttrs": item_result.get("m2RuleFilledAttrs") or [],
    }
    for key in ("visual", "visualEvidenceDigest", "bindingRuleId", "httpStatus", "warningCount", "singlePassVlm"):
        if key in raw_trace:
            compact[key] = raw_trace[key]
    if "visual" in compact:
        compact["m2ReleaseDigest"] = item_result.get("m2ReleaseDigest")
    if isinstance(warnings, list) and warnings:
        compact["warningCount"] = len(warnings)
    if item_result.get("status") != "ok":
        compact["failedStep"] = item_result.get("failedStep")
        compact["errorType"] = item_result.get("errorType")
        compact["errorMessage"] = item_result.get("errorMessage")
    return compact


def _full_visual_trace(result):
    # Model decisions, unconsumed text and free-form warnings do not belong
    # in the working ledger. Structured visual replies already live in visual.
    trace = result["trace"]
    safe = build_compact_batch_trace(result)
    for key in ("profileDigests", "visualLatencyMs", "jobId"):
        if key in trace:
            safe[key] = trace[key]
    for stage, keys in (
        ("route", ("method", "reason", "category", "calls4b", "calls4bImage", "calls4bText")),
        ("extract", ("terminal", "structuredLocked", "structuredCandidates", "visualEvidence")),
    ):
        if stage in trace:
            safe[stage] = {k: trace[stage][k] for k in keys if k in trace[stage]}
    return safe


def _open_txn_conn(store: ProductIntelStore) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(store.db_path),
        timeout=30.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _ensure_release_and_declared_groups_conn(
    conn: sqlite3.Connection,
    *,
    profile_id: str,
    m2_release: CompiledM2Release,
    now: str,
    group_total_deltas: dict[tuple[str, str], int],
    seed_declared_groups: bool,
) -> None:
    """Persist immutable M2 release snapshot in `pi_v4_release` and optionally seed declared 0-hit groups."""
    existing_rel = conn.execute(
        "SELECT profile_id, release_digest FROM pi_v4_release WHERE release_id = ?",
        (m2_release.release_id,),
    ).fetchone()
    if existing_rel and tuple(existing_rel) != (profile_id, m2_release.release_digest):
        raise Conflict("Release identity or digest mismatch")
    if existing_rel is None:
        eff_parent_id = m2_release.parent_release_id
        if eff_parent_id:
            parent_exists = conn.execute(
                "SELECT 1 FROM pi_v4_release WHERE release_id = ?",
                (eff_parent_id,),
            ).fetchone()
            if parent_exists is None:
                eff_parent_id = None
        conn.execute(
            """
            INSERT INTO pi_v4_release (
                release_id, profile_id, parent_release_id, release_digest,
                key_encoding_version, lexicon_version, lexicon_manifest_sha256,
                equivalence_table_sha256, approved_batch_id, snapshot_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                m2_release.release_id,
                profile_id,
                eff_parent_id,
                m2_release.release_digest,
                m2_release.key_encoding_version,
                m2_release.lexicon_version,
                m2_release.lexicon_manifest_sha256,
                m2_release.equivalence_table_sha256,
                m2_release.approved_batch_id,
                _compact_json(m2_release.raw_snapshot),
                now,
            ),
        )

    # Set active_release_id on profile if unset or seeding explicitly
    if seed_declared_groups:
        conn.execute(
            "UPDATE pi_profiles SET active_release_id = ?, updated_at = ? WHERE id = ?",
            (m2_release.release_id, now, profile_id),
        )
    else:
        conn.execute(
            "UPDATE pi_profiles SET active_release_id = COALESCE(active_release_id, ?), updated_at = ? WHERE id = ?",
            (m2_release.release_id, now, profile_id),
        )

    # Backfill target_concept_id on category route anchor groups if missing (closed-attribute A12 catalog contract)
    missing_cat_rows = conn.execute(
        """
        SELECT id, canonical_name FROM pi_attr_groups
        WHERE profile_id = ? AND attr_code = 'category' AND status IN ('active', 'pending')
          AND (target_concept_id IS NULL OR target_concept_id = '')
        """,
        (profile_id,),
    ).fetchall()
    if missing_cat_rows and getattr(m2_release, "lexicon", None) is not None:
        cat_updates: list[tuple[Any, ...]] = []
        for crow in missing_cat_rows:
            chit = m2_release.lexicon.lookup("category", str(crow["canonical_name"] or ""))
            if chit.matched and chit.concept_id:
                cat_updates.append((chit.concept_id, "concept", now, str(crow["id"])))
        if cat_updates:
            conn.executemany(
                "UPDATE pi_attr_groups SET target_concept_id = ?, value_type = COALESCE(value_type, ?), updated_at = ? WHERE id = ?",
                cat_updates,
            )

    if not seed_declared_groups or not m2_release.declared_groups:
        return

    for dg in m2_release.declared_groups:
        row = conn.execute(
            """
            SELECT id, natural_key_json, declared_in_release_id
            FROM pi_attr_groups
            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?
            """,
            (profile_id, dg.attr_code, dg.scope_key, dg.group_code),
        ).fetchone()
        if row is not None:
            stored_nk = str(row["natural_key_json"] or "")
            if stored_nk and stored_nk != dg.natural_key_json:
                raise RuntimeError(
                    f"group_code collision for declared group {dg.group_code}: "
                    f"stored={stored_nk} vs new={dg.natural_key_json}"
                )
            if not row["declared_in_release_id"]:
                conn.execute(
                    "UPDATE pi_attr_groups SET declared_in_release_id = ?, updated_at = ? WHERE id = ?",
                    (m2_release.release_id, now, row["id"]),
                )
        else:
            gid = f"grp_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO pi_attr_groups (
                    id, profile_id, attr_code, scope_key, group_code, canonical_name,
                    status, hit_count, natural_key_json, value_type, target_concept_id,
                    declared_in_release_id, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    gid,
                    profile_id,
                    dg.attr_code,
                    dg.scope_key,
                    dg.group_code,
                    dg.canonical_name,
                    dg.status,
                    dg.natural_key_json,
                    dg.value_type,
                    dg.target_concept_id,
                    m2_release.release_id,
                    now,
                    now,
                ),
            )
            group_total_deltas[(dg.attr_code, dg.status)] += 1


def _commit_single_chunk(
    store: ProductIntelStore,
    *,
    profile_id: str,
    profile_version: int,
    chunk_items: list[dict[str, Any]],
    m2_release: CompiledM2Release | None,
    compact_trace: bool,
    seed_declared_groups: bool,
    inject_error_hook: Callable[[sqlite3.Connection], None] | None = None,
    allow_maintenance_job_id: str | None = None,
    defer_wal_checkpoint: bool = False,
    checkpoint: v4_checkpoint.Checkpoint | None = None,
) -> dict[str, Any]:
    """Commit ONE chunk (≤ 32 items) inside a single `BEGIN IMMEDIATE` transaction."""
    t_wall0 = time.perf_counter()
    t_cpu0 = time.process_time()

    progress = {}
    if checkpoint is not None:
        if seed_declared_groups or allow_maintenance_job_id or len(chunk_items) > DEFAULT_MAX_CHUNK_SIZE:
            raise ValueError("One ordinary checkpoint requires one block of at most 32")
        with store._borrow_readonly_conn() as reader:
            receipt = v4_checkpoint.confirmation(reader, checkpoint)
            if receipt:
                return receipt
        checkpoint = checkpoint.recheck()

    item_keys: list[str] = []
    for entry in chunk_items:
        res = entry["result"]
        ik = entry.get("itemKey") or build_v4_item_key(
            source_dataset=res.get("sourceDataset"),
            source_record_id=res.get("recordId"),
            content_hash=str(res.get("contentHash") or ""),
        )
        entry["itemKey"] = ik
        item_keys.append(ik)

    unique_item_keys = list(dict.fromkeys(item_keys))
    new_groups_created = 0
    new_aliases_created = 0
    cleaned_dynamic_groups = 0
    obs_added_count = 0
    obs_removed_count = 0

    wal_checkpoint_info: dict[str, Any] | None = None
    with store._lock:
        conn = store.get_v4_writer_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = utc_now_iso()
            store._check_profile_maintenance_conn(conn, profile_id, allow_job_id=allow_maintenance_job_id)
            if allow_maintenance_job_id:
                owner = conn.execute("SELECT maintenance_job_id FROM pi_profiles WHERE id=?", (profile_id,)).fetchone()
                if not owner or owner[0] != allow_maintenance_job_id:
                    raise Conflict("Maintenance ownership lost")
            if checkpoint is not None:
                receipt = v4_checkpoint.confirmation(conn, checkpoint)
                if receipt:
                    conn.rollback()
                    return receipt
                state = v4_checkpoint.validate(conn, checkpoint, profile_id, profile_version, m2_release, chunk_items)
                unique_item_keys = [entry["itemKey"] for entry in chunk_items]
            group_total_deltas: dict[tuple[str, str], int] = defaultdict(int)

            # Seed pi_v4_group_totals once per profile from any pre-existing groups (e.g. route anchors / imported vocab)
            if profile_id not in store._v4_ensured_totals_profiles:
                has_totals = conn.execute(
                    "SELECT 1 FROM pi_v4_group_totals WHERE profile_id = ? LIMIT 1",
                    (profile_id,),
                ).fetchone()
                if has_totals is None:
                    conn.execute(
                        """
                        INSERT INTO pi_v4_group_totals (profile_id, attr_code, status, group_count, updated_at)
                        SELECT profile_id, attr_code, status, COUNT(*), ?
                        FROM pi_attr_groups
                        WHERE profile_id = ?
                        GROUP BY profile_id, attr_code, status
                        """,
                        (now, profile_id),
                    )
                store._v4_ensured_totals_profiles.add(profile_id)

            if m2_release is not None and checkpoint is None:
                if m2_release.visual_binding and not allow_maintenance_job_id:
                    active = conn.execute("""SELECT p.version,p.active_release_id,r.release_digest
                        FROM pi_profiles p LEFT JOIN pi_v4_release r ON r.release_id=p.active_release_id
                        AND r.profile_id=p.id WHERE p.id=?""", (profile_id,)).fetchone()
                    if not active or active[0] != profile_version or (
                        active[1] and tuple(active)[1:] != (m2_release.release_id, m2_release.release_digest)
                    ):
                        raise Conflict("Visual projection requires the current profile and release")
                rel_cache_key = (profile_id, m2_release.release_id)
                if seed_declared_groups or rel_cache_key not in store._v4_ensured_releases:
                    _ensure_release_and_declared_groups_conn(
                        conn,
                        profile_id=profile_id,
                        m2_release=m2_release,
                        now=now,
                        group_total_deltas=group_total_deltas,
                        seed_declared_groups=seed_declared_groups,
                    )
                    store._v4_ensured_releases.add(rel_cache_key)

            # --------------------------------------------------------------
            # Step 1a: Batch-read existing pi_items and pi_item_observations
            # --------------------------------------------------------------
            existing_items_by_key: dict[str, dict[str, Any]] = {}
            old_groups_by_key: dict[str, set[str]] = defaultdict(set)
            old_obs_by_key: dict[str, dict[tuple[str, str, str], str]] = defaultdict(dict)
            old_aliases_by_key: dict[str, set[str]] = defaultdict(set)

            if unique_item_keys:
                ph = ",".join("?" for _ in unique_item_keys)
                for row in conn.execute(
                    f"""
                    SELECT id, item_key, status, groups_json, last_success_release_id
                    FROM pi_items
                    WHERE profile_id = ? AND item_key IS NOT NULL AND item_key != '' AND item_key IN ({ph})
                    """,
                    [profile_id, *unique_item_keys],
                ).fetchall():
                    ik = str(row["item_key"])
                    gobj = _safe_json_loads(row["groups_json"], {})
                    has_prior_success = (
                        str(row["status"] or "").lower() in ("completed", "ok")
                        or row["last_success_release_id"] is not None
                    )
                    existing_items_by_key[ik] = {
                        "id": str(row["id"]),
                        "status": str(row["status"] or ""),
                        "has_prior_success": has_prior_success,
                        "last_success_release_id": row["last_success_release_id"],
                    }
                    if has_prior_success:
                        old_groups_by_key[ik] = extract_persisted_group_ids(gobj)

                for orow in conn.execute(
                    f"""
                    SELECT item_key, attr_code, scope_key, alias_id, source
                    FROM pi_item_observations
                    WHERE profile_id = ? AND item_key IN ({ph})
                    """,
                    [profile_id, *unique_item_keys],
                ).fetchall():
                    ik = str(orow["item_key"])
                    okey = (str(orow["attr_code"]), str(orow["scope_key"]), str(orow["alias_id"]))
                    old_obs_by_key[ik][okey] = str(orow["source"] or "text")
                    old_aliases_by_key[ik].add(str(orow["alias_id"]))

            # --------------------------------------------------------------
            # Step 1b: Batch-resolve & create needed groups and aliases
            # --------------------------------------------------------------
            # Key: (attr_code, scope_key, group_code) -> representative entry dict
            needed_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
            all_ok_entries_per_item: list[list[dict[str, Any]]] = []
            for entry in chunk_items:
                res = entry["result"]
                if str(res.get("status") or "").lower() != "ok":
                    all_ok_entries_per_item.append([])
                    continue
                g_dicts = _iter_group_entry_dicts(res.get("groups"))
                all_ok_entries_per_item.append(g_dicts)
                for gd in g_dicts:
                    gk = (str(gd["attrCode"]), str(gd.get("scopeKey") or ""), str(gd["groupCode"]))
                    if gk not in needed_groups:
                        needed_groups[gk] = gd

            group_id_by_key: dict[tuple[str, str, str], str] = {}
            group_meta_by_id: dict[str, dict[str, Any]] = {}

            if needed_groups:
                # Group by (attr_code, scope_key) so SQLite uses UNIQUE(profile_id, attr_code, scope_key, group_code) O(log G) seek!
                gcodes_by_attr_scope: dict[tuple[str, str], list[str]] = defaultdict(list)
                for ac_g, sk_g, gc_g in needed_groups:
                    gcodes_by_attr_scope[(ac_g, sk_g)].append(gc_g)
                for (ac_g, sk_g), gc_list in gcodes_by_attr_scope.items():
                    for g_off in range(0, len(gc_list), 400):
                        g_slice = gc_list[g_off : g_off + 400]
                        ph_g = ",".join("?" for _ in g_slice)
                        for grow in conn.execute(
                            f"""
                            SELECT id, attr_code, scope_key, group_code, canonical_name, status, natural_key_json, declared_in_release_id
                            FROM pi_attr_groups
                            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code IN ({ph_g})
                            """,
                            [profile_id, ac_g, sk_g, *g_slice],
                        ).fetchall():
                            gk = (str(grow["attr_code"]), str(grow["scope_key"]), str(grow["group_code"]))
                            if gk in needed_groups:
                                want_nk = str(needed_groups[gk].get("naturalKeyJson") or "")
                                stored_nk = str(grow["natural_key_json"] or "")
                                if stored_nk and want_nk and stored_nk != want_nk:
                                    raise RuntimeError(
                                        f"SHA-256 group_code natural_key collision detected for {gk}: "
                                        f"stored={stored_nk} != new={want_nk}"
                                    )
                                gid = str(grow["id"])
                                group_id_by_key[gk] = gid
                                group_meta_by_id[gid] = {
                                    "attr_code": str(grow["attr_code"]),
                                    "scope_key": str(grow["scope_key"]),
                                    "canonical_name": str(grow["canonical_name"] or ""),
                                    "status": str(grow["status"]),
                                    "declared_in_release_id": grow["declared_in_release_id"],
                                }

                new_group_rows: list[tuple[Any, ...]] = []
                for gk, gd in needed_groups.items():
                    if gk in group_id_by_key:
                        continue
                    gid = f"grp_{uuid.uuid4().hex[:12]}"
                    vtype_g = str(gd.get("valueType") or "")
                    if gd.get("isPendingOov") or vtype_g in ("pending_raw", "pending_oov"):
                        g_status = "pending"
                    else:
                        g_status = str(gd.get("status") or "active")
                    decl_rel = gd.get("declaredInReleaseId")
                    g_canon = str(gd.get("canonicalName") or gk[2])
                    new_group_rows.append(
                        (
                            gid,
                            profile_id,
                            gk[0],
                            gk[1],
                            gk[2],
                            g_canon,
                            g_status,
                            str(gd.get("naturalKeyJson") or ""),
                            str(gd.get("valueType") or ""),
                            gd.get("targetConceptId"),
                            decl_rel,
                            now,
                            now,
                        )
                    )
                    group_id_by_key[gk] = gid
                    group_meta_by_id[gid] = {
                        "attr_code": gk[0],
                        "scope_key": gk[1],
                        "canonical_name": g_canon,
                        "status": g_status,
                        "declared_in_release_id": decl_rel,
                    }
                    group_total_deltas[(gk[0], g_status)] += 1
                    new_groups_created += 1

                if new_group_rows:
                    conn.executemany(
                        """
                        INSERT INTO pi_attr_groups (
                            id, profile_id, attr_code, scope_key, group_code, canonical_name,
                            status, hit_count, natural_key_json, value_type, target_concept_id,
                            declared_in_release_id, has_extra_alias, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 0, 1, ?, ?)
                        """,
                        new_group_rows,
                    )

            # Resolve aliases and enforce cross-scope invariant (Reviewer #2!)
            # Key: (attr_code, alias_scope_key, normalized_alias) -> (target_gid, gd)
            needed_aliases: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {}
            for g_dicts in all_ok_entries_per_item:
                for gd in g_dicts:
                    gk = (str(gd["attrCode"]), str(gd.get("scopeKey") or ""), str(gd["groupCode"]))
                    gid = group_id_by_key[gk]
                    gd["groupId"] = gid
                    a_scope = str(gd.get("aliasScopeKey") if gd.get("aliasScopeKey") is not None else gk[1])
                    norm_a = str(gd.get("normalizedAlias") or "").strip()
                    if not norm_a:
                        continue
                    # Enforce legal scope attachment:
                    # 1. Same attr_code
                    # 2. Same scope_key OR target group is unscoped (brand-scoped alias -> shared style group!)
                    gmeta = group_meta_by_id[gid]
                    if gmeta["attr_code"] != gk[0]:
                        raise ValueError(
                            f"Cross-attribute alias attachment rejected: alias attr={gk[0]} vs group attr={gmeta['attr_code']}"
                        )
                    if a_scope != gmeta["scope_key"] and gmeta["scope_key"] != "":
                        raise ValueError(
                            f"Illegal cross-scope alias attachment rejected: alias scope={a_scope!r} -> group scope={gmeta['scope_key']!r}"
                        )
                    ak = (gk[0], a_scope, norm_a)
                    prev = needed_aliases.get(ak)
                    if prev is not None and prev[0] != gid:
                        raise ValueError(
                            f"Conflicting alias target within chunk for {ak}: {prev[0]} vs {gid}"
                        )
                    needed_aliases[ak] = (gid, gd)

            alias_id_by_key: dict[tuple[str, str, str], str] = {}
            if needed_aliases:
                # Group by (attr_code, scope_key) so SQLite uses UNIQUE(profile_id, attr_code, scope_key, normalized_alias) O(log A) seek!
                aliases_by_attr_scope: dict[tuple[str, str], list[str]] = defaultdict(list)
                for ac_a, sk_a, na_a in needed_aliases:
                    aliases_by_attr_scope[(ac_a, sk_a)].append(na_a)
                repoint_alias_rows: list[tuple[Any, ...]] = []
                for (ac_a, sk_a), na_list in aliases_by_attr_scope.items():
                    for a_off in range(0, len(na_list), 400):
                        a_slice = na_list[a_off : a_off + 400]
                        ph_a = ",".join("?" for _ in a_slice)
                        for arow in conn.execute(
                            f"""
                            SELECT id, attr_code, scope_key, normalized_alias, group_id, rule_id, rule_kind, declared_in_release_id
                            FROM pi_attr_aliases
                            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias IN ({ph_a})
                            """,
                            [profile_id, ac_a, sk_a, *a_slice],
                        ).fetchall():
                            ak = (str(arow["attr_code"]), str(arow["scope_key"]), str(arow["normalized_alias"]))
                            if ak not in needed_aliases:
                                continue
                            want_gid, gd = needed_aliases[ak]
                            aid = str(arow["id"])
                            want_al_decl = (
                                gd.get("aliasDeclaredInReleaseId")
                                if "aliasDeclaredInReleaseId" in gd
                                else gd.get("declaredInReleaseId")
                            )
                            if (
                                str(arow["group_id"]) != want_gid
                                or arow["rule_id"] != gd.get("ruleId")
                                or arow["rule_kind"] != gd.get("ruleKind")
                                or arow["declared_in_release_id"] != want_al_decl
                            ):
                                # Repoint existing alias to new target group or update rule metadata
                                repoint_alias_rows.append(
                                    (
                                        want_gid,
                                        gd.get("ruleId"),
                                        gd.get("ruleKind"),
                                        want_al_decl,
                                        now,
                                        aid,
                                    )
                                )
                            alias_id_by_key[ak] = aid

                if repoint_alias_rows:
                    conn.executemany(
                        """
                        UPDATE pi_attr_aliases
                        SET group_id = ?, rule_id = ?, rule_kind = ?, declared_in_release_id = ?, last_hit_at = ?
                        WHERE id = ?
                        """,
                        repoint_alias_rows,
                    )

                new_alias_rows: list[tuple[Any, ...]] = []
                for ak, (target_gid, gd) in needed_aliases.items():
                    if ak in alias_id_by_key:
                        continue
                    aid = f"als_{uuid.uuid4().hex[:12]}"
                    want_al_decl = (
                        gd.get("aliasDeclaredInReleaseId")
                        if "aliasDeclaredInReleaseId" in gd
                        else gd.get("declaredInReleaseId")
                    )
                    raw_al = str(gd.get("rawAlias") or ak[2])
                    gmeta_a = group_meta_by_id.get(target_gid)
                    diff_flag = (
                        alias_differs_from_canon(raw_al, ak[2], str(gmeta_a["canonical_name"]))
                        if gmeta_a is not None and gmeta_a.get("canonical_name") is not None
                        else 1
                    )
                    new_alias_rows.append(
                        (
                            aid,
                            profile_id,
                            ak[0],
                            ak[1],
                            target_gid,
                            raw_al,
                            ak[2],
                            str(gd.get("ruleKind") or "v4_m2"),
                            now,
                            gd.get("ruleId"),
                            gd.get("ruleKind"),
                            want_al_decl,
                            diff_flag,
                            now,
                        )
                    )
                    alias_id_by_key[ak] = aid
                    new_aliases_created += 1

                if new_alias_rows:
                    conn.executemany(
                        """
                        INSERT INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, hit_count, last_hit_at,
                            rule_id, rule_kind, declared_in_release_id, differs_from_canon, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                        """,
                        new_alias_rows,
                    )

            # --------------------------------------------------------------
            # Step 2: Per-item set diff for aliases AND deduplicated groups
            # --------------------------------------------------------------
            alias_deltas: dict[str, int] = defaultdict(int)
            group_deltas: dict[str, int] = defaultdict(int)
            obs_to_delete: list[tuple[str, str, str, str, str]] = []
            obs_to_insert: list[tuple[str, str, str, str, str, str, str]] = []
            item_write_ops: list[dict[str, Any]] = []

            for idx, entry in enumerate(chunk_items):
                res = entry["result"]
                ik = entry["itemKey"]
                is_ok = str(res.get("status") or "").lower() == "ok"
                prev_item = existing_items_by_key.get(ik)

                if not is_ok:
                    # Failed attempt:
                    # - If prior success exists -> preserve old attributes/groups/observations/hit_counts!
                    # - Only record last_attempt_status='failed', last_attempt_error, last_attempt_at.
                    err_str = f"[{res.get('failedStep') or 'unknown'}:{res.get('errorType') or 'error'}] {res.get('errorMessage') or ''}".strip()
                    if prev_item is not None and prev_item["has_prior_success"]:
                        item_write_ops.append(
                            {
                                "mode": "update_failed_attempt_only",
                                "entry": entry,
                                "id": prev_item["id"],
                                "itemKey": ik,
                                "error": err_str,
                            }
                        )
                        res["itemId"] = prev_item["id"]
                    else:
                        iid = prev_item["id"] if prev_item is not None else f"item_{uuid.uuid4().hex[:12]}"
                        item_write_ops.append(
                            {
                                "mode": "upsert_first_failed",
                                "id": iid,
                                "itemKey": ik,
                                "entry": entry,
                                "error": err_str,
                            }
                        )
                        existing_items_by_key[ik] = {
                            "id": iid,
                            "status": "failed",
                            "has_prior_success": False,
                            "last_success_release_id": None,
                        }
                        res["itemId"] = iid
                    continue

                # Successful item: compute new observation set and new deduplicated group ID set
                g_dicts = all_ok_entries_per_item[idx]
                new_obs_map: dict[tuple[str, str, str], str] = {}
                new_alias_set: set[str] = set()
                new_group_set: set[str] = set()

                for gd in g_dicts:
                    gk = (str(gd["attrCode"]), str(gd.get("scopeKey") or ""), str(gd["groupCode"]))
                    gid = group_id_by_key[gk]
                    gd["groupId"] = gid
                    new_group_set.add(gid)

                    a_scope = str(gd.get("aliasScopeKey") if gd.get("aliasScopeKey") is not None else gk[1])
                    norm_a = str(gd.get("normalizedAlias") or "").strip()
                    if norm_a:
                        ak = (gk[0], a_scope, norm_a)
                        aid = alias_id_by_key[ak]
                        gd["aliasId"] = aid
                        new_alias_set.add(aid)
                        attr = (res.get("attributes") or {}).get(gk[0]) or {}
                        obs_src = "image" if attr.get("source") == "image" else str(gd.get("ruleKind") or "text")
                        new_obs_map[(gk[0], a_scope, aid)] = obs_src

                old_obs_map = old_obs_by_key.get(ik, {})
                old_alias_set = old_aliases_by_key.get(ik, set())
                old_group_set = old_groups_by_key.get(ik, set())

                # Observation set diff
                for okey in set(old_obs_map.keys()) - set(new_obs_map.keys()):
                    obs_to_delete.append((profile_id, ik, okey[0], okey[1], okey[2]))
                for okey, source in new_obs_map.items():
                    if old_obs_map.get(okey) != source:
                        obs_to_insert.append((profile_id, ik, okey[0], okey[1], okey[2], source, now))

                # Alias hit_count set diff
                for aid in new_alias_set - old_alias_set:
                    alias_deltas[aid] += 1
                for aid in old_alias_set - new_alias_set:
                    alias_deltas[aid] -= 1

                # Group hit_count set diff (STRICTLY deduplicated per item — NEVER sum of aliases!)
                for gid in new_group_set - old_group_set:
                    group_deltas[gid] += 1
                for gid in old_group_set - new_group_set:
                    group_deltas[gid] -= 1

                # Update in-memory state in case same item_key appears again in same chunk
                old_obs_by_key[ik] = new_obs_map
                old_aliases_by_key[ik] = new_alias_set
                old_groups_by_key[ik] = new_group_set

                iid = prev_item["id"] if prev_item is not None else f"item_{uuid.uuid4().hex[:12]}"
                res["itemId"] = iid
                existing_items_by_key[ik] = {
                    "id": iid,
                    "status": "completed",
                    "has_prior_success": True,
                    "last_success_release_id": m2_release.release_id if m2_release else res.get("m2ReleaseId"),
                }
                item_write_ops.append(
                    {
                        "mode": "upsert_ok",
                        "id": iid,
                        "itemKey": ik,
                        "entry": entry,
                    }
                )

            # --------------------------------------------------------------
            # Step 3: Write observations, hit_count deltas, dynamic cleanup, totals, pi_items
            # --------------------------------------------------------------
            if obs_to_delete:
                conn.executemany(
                    """
                    DELETE FROM pi_item_observations
                    WHERE profile_id = ? AND item_key = ? AND attr_code = ? AND scope_key = ? AND alias_id = ?
                    """,
                    obs_to_delete,
                )
                obs_removed_count = len(obs_to_delete)

            if obs_to_insert:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO pi_item_observations (
                        profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    obs_to_insert,
                )
                obs_added_count = len(obs_to_insert)

            # Apply alias hit_count deltas (batched executemany) and verify non-negative
            pos_alias_updates: list[tuple[int, str, str]] = []
            neg_alias_updates: list[tuple[int, str]] = []
            touched_neg_aliases: list[str] = []
            for aid, delta in alias_deltas.items():
                if delta == 0:
                    continue
                if delta > 0:
                    pos_alias_updates.append((delta, now, aid))
                else:
                    neg_alias_updates.append((delta, aid))
                    touched_neg_aliases.append(aid)

            if pos_alias_updates:
                conn.executemany(
                    "UPDATE pi_attr_aliases SET hit_count = hit_count + ?, last_hit_at = ? WHERE id = ?",
                    pos_alias_updates,
                )
            if neg_alias_updates:
                conn.executemany(
                    "UPDATE pi_attr_aliases SET hit_count = hit_count + ? WHERE id = ?",
                    neg_alias_updates,
                )

            if touched_neg_aliases:
                ph_na = ",".join("?" for _ in touched_neg_aliases)
                bad_a = conn.execute(
                    f"SELECT id, hit_count FROM pi_attr_aliases WHERE id IN ({ph_na}) AND hit_count < 0",
                    touched_neg_aliases,
                ).fetchall()
                if bad_a:
                    raise RuntimeError(
                        f"Negative alias hit_count detected: {[(r['id'], r['hit_count']) for r in bad_a]}"
                    )

            # Apply group hit_count deltas (batched executemany) and verify non-negative
            group_updates: list[tuple[int, str, str]] = []
            touched_dec_groups: list[str] = []
            for gid, delta in group_deltas.items():
                if delta == 0:
                    continue
                group_updates.append((delta, now, gid))
                if delta < 0:
                    touched_dec_groups.append(gid)

            if group_updates:
                conn.executemany(
                    "UPDATE pi_attr_groups SET hit_count = hit_count + ?, updated_at = ? WHERE id = ?",
                    group_updates,
                )

            if touched_dec_groups:
                ph_ng = ",".join("?" for _ in touched_dec_groups)
                bad_g = conn.execute(
                    f"SELECT id, hit_count FROM pi_attr_groups WHERE id IN ({ph_ng}) AND hit_count < 0",
                    touched_dec_groups,
                ).fetchall()
                if bad_g:
                    raise RuntimeError(
                        f"Negative group hit_count detected: {[(r['id'], r['hit_count']) for r in bad_g]}"
                    )

                # Remove dynamic 0-hit unreferenced groups (declared_in_release_id IS NULL)
                empty_dyn = conn.execute(
                    f"""
                    SELECT g.id, g.attr_code, g.status
                    FROM pi_attr_groups g
                    WHERE g.id IN ({ph_ng})
                      AND g.hit_count = 0
                      AND g.declared_in_release_id IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM pi_item_observations o
                          JOIN pi_attr_aliases a ON a.id = o.alias_id
                          WHERE a.group_id = g.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM pi_tree_nodes n WHERE n.route_group_id = g.id
                      )
                    """,
                    touched_dec_groups,
                ).fetchall()
                if empty_dyn:
                    del_gids = [str(r["id"]) for r in empty_dyn]
                    ph_dg = ",".join("?" for _ in del_gids)
                    conn.execute(f"DELETE FROM pi_attr_groups WHERE id IN ({ph_dg})", del_gids)
                    for r in empty_dyn:
                        group_total_deltas[(str(r["attr_code"]), str(r["status"]))] -= 1
                    cleaned_dynamic_groups = len(del_gids)

            # Update materialized pi_v4_group_totals (batched)
            total_rows = [
                (profile_id, acode, st, delta, now)
                for (acode, st), delta in group_total_deltas.items()
                if delta != 0
            ]
            if total_rows:
                conn.executemany(
                    """
                    INSERT INTO pi_v4_group_totals (profile_id, attr_code, status, group_count, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(profile_id, attr_code, status)
                    DO UPDATE SET group_count = group_count + excluded.group_count, updated_at = excluded.updated_at
                    """,
                    total_rows,
                )
                bad_tot = conn.execute(
                    "SELECT attr_code, status, group_count FROM pi_v4_group_totals WHERE profile_id = ? AND group_count < 0",
                    (profile_id,),
                ).fetchall()
                if bad_tot:
                    raise RuntimeError(
                        f"Negative pi_v4_group_totals detected: {[dict(r) for r in bad_tot]}"
                    )

            # Upsert pi_items rows (deduplicated by last op per item_key within chunk, batched via executemany)
            final_op_by_key: dict[str, dict[str, Any]] = {}
            for op in item_write_ops:
                final_op_by_key[op["itemKey"]] = op

            failed_attempt_rows: list[tuple[Any, ...]] = []
            first_failed_rows: list[tuple[Any, ...]] = []
            upsert_ok_rows: list[tuple[Any, ...]] = []

            for op in final_op_by_key.values():
                mode = op["mode"]
                entry = op["entry"]
                value = entry.get("inputDigest") if checkpoint else None
                seen = encode(entry.get("sourceRevision")) if checkpoint else None
                if mode == "update_failed_attempt_only":
                    failed_attempt_rows.append((seen, value, op["error"], now, now, op["id"]))
                    continue

                res = entry["result"]
                field_texts = entry.get("fieldTexts") or {}
                images = entry.get("images") or []
                if "visual" in (res.get("trace") or {}):
                    images = [ref for ref in images if not str(ref).lower().startswith("data:")]
                source_revision = entry.get("sourceRevision")
                input_text = entry.get("inputText")
                if input_text is None:
                    input_text = "\n".join(f"{k}: {v}" for k, v in field_texts.items())

                trace_obj = res.get("trace") or {}
                if compact_trace:
                    trace_obj = build_compact_batch_trace(res)
                elif "visual" in trace_obj:
                    trace_obj = _full_visual_trace(res)
                rel_id = m2_release.release_id if m2_release is not None else res.get("m2ReleaseId")

                if mode == "upsert_first_failed":
                    first_failed_rows.append(
                        (
                            op["id"],
                            profile_id,
                            profile_version,
                            op["itemKey"],
                            res.get("sourceDataset") or None,
                            res.get("recordId") or None,
                            None if checkpoint else source_revision,
                            input_text,
                            _compact_json(images),
                            _compact_json(field_texts),
                            _compact_json(trace_obj),
                            str(res.get("contentHash") or ""),
                            op["error"],
                            op["error"],
                            now,
                            now,
                            now,
                            seen,
                            value,
                        )
                    )
                else:
                    calls = trace_obj.get("calls") or res.get("calls") or {}
                    spv = trace_obj.get("singlePassVlm") if isinstance(trace_obj.get("singlePassVlm"), Mapping) else {}
                    img_trig = int(bool(calls.get("calls4bImage") or calls.get("calls9bVisual") or spv.get("usedImage")))
                    routed_cat = str(res.get("category") or "").strip() or None
                    canon_brand = res.get("canonicalBrand") or None
                    oov_evs = entry.get("m1OovEvidences")
                    if oov_evs is None:
                        oov_evs = res.get("oovEvidences") or []
                    upsert_ok_rows.append(
                        (
                            op["id"],
                            profile_id,
                            profile_version,
                            op["itemKey"],
                            res.get("sourceDataset") or None,
                            res.get("recordId") or None,
                            source_revision,
                            input_text,
                            _compact_json(images),
                            _compact_json(field_texts),
                            _compact_json(oov_evs),
                            routed_cat,
                            canon_brand,
                            _compact_json(res.get("attributes") or {}),
                            _compact_json(res.get("groups") or {}),
                            _compact_json(res.get("matchedNodePath") or []),
                            _compact_json(trace_obj),
                            str(res.get("contentHash") or ""),
                            img_trig,
                            rel_id,
                            now,
                            now,
                            now,
                            seen,
                            value,
                            value,
                        )
                    )

            if failed_attempt_rows:
                conn.executemany(
                    """
                    UPDATE pi_items
                    SET v4_row_version = v4_row_version + 1,
                        v4_seen_revision = ?, v4_seen_digest = ?,
                        last_attempt_status = 'failed',
                        last_attempt_error = ?,
                        last_attempt_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    failed_attempt_rows,
                )

            # A maintenance projection is not a new extraction attempt.
            attempt_fields = "" if allow_maintenance_job_id else """
                    v4_seen_revision = excluded.v4_seen_revision,
                    v4_seen_digest = excluded.v4_seen_digest,
                    v4_input_digest = excluded.v4_input_digest,
                    last_attempt_status = 'completed',
                    last_attempt_error = NULL,
                    last_attempt_at = excluded.last_attempt_at,"""
            first_failed_sql = """
                    INSERT INTO pi_items (
                        id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                        source_revision, input_text, input_images_json, bound_fields_json,
                        oov_evidences_json, routed_category, canonical_brand,
                        attributes_json, groups_json, discovered_attributes_json,
                        matched_node_path_json, trace_json, content_hash, image_triggered,
                        status, error_message, last_success_release_id,
                        last_attempt_status, last_attempt_error, last_attempt_at,
                        created_at, updated_at, v4_row_version, v4_seen_revision, v4_seen_digest
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 'FAILED', NULL, '{}', '{}', '[]', '[]', ?, ?, 0, 'failed', ?, NULL, 'failed', ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        v4_row_version = v4_row_version + 1,
                        v4_seen_revision = excluded.v4_seen_revision,
                        v4_seen_digest = excluded.v4_seen_digest,
                        profile_version = excluded.profile_version,
                        source_revision = excluded.source_revision,
                        input_text = excluded.input_text,
                        input_images_json = excluded.input_images_json,
                        bound_fields_json = excluded.bound_fields_json,
                        trace_json = excluded.trace_json,
                        content_hash = excluded.content_hash,
                        status = 'failed',
                        error_message = excluded.error_message,
                        last_attempt_status = 'failed',
                        last_attempt_error = excluded.last_attempt_error,
                        last_attempt_at = excluded.last_attempt_at,
                        updated_at = excluded.updated_at
                    """
            success_sql = f"""
                    INSERT INTO pi_items (
                        id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                        source_revision, input_text, input_images_json, bound_fields_json,
                        oov_evidences_json, routed_category, canonical_brand,
                        attributes_json, groups_json, discovered_attributes_json,
                        matched_node_path_json, trace_json, content_hash, image_triggered,
                        status, error_message, last_success_release_id,
                        last_attempt_status, last_attempt_error, last_attempt_at,
                        created_at, updated_at, v4_row_version, v4_seen_revision, v4_seen_digest, v4_input_digest
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, 'completed', NULL, ?, 'completed', NULL, ?, ?, ?, 1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        v4_row_version = v4_row_version + 1,
                        profile_version = excluded.profile_version,
                        source_dataset = excluded.source_dataset,
                        source_record_id = excluded.source_record_id,
                        source_revision = excluded.source_revision,
                        input_text = excluded.input_text,
                        input_images_json = excluded.input_images_json,
                        bound_fields_json = excluded.bound_fields_json,
                        oov_evidences_json = excluded.oov_evidences_json,
                        routed_category = excluded.routed_category,
                        canonical_brand = excluded.canonical_brand,
                        attributes_json = excluded.attributes_json,
                        groups_json = excluded.groups_json,
                        matched_node_path_json = excluded.matched_node_path_json,
                        trace_json = excluded.trace_json,
                        content_hash = excluded.content_hash,
                        image_triggered = excluded.image_triggered,
                        status = 'completed',
                        error_message = NULL,
                        last_success_release_id = excluded.last_success_release_id,
                        {attempt_fields}
                        updated_at = excluded.updated_at
                    """
            if first_failed_rows and upsert_ok_rows:
                # Preserve first-insert order for mixed outcome batches as well.
                # Each item already has one final operation in source order.
                failures = iter(first_failed_rows)
                successes = iter(upsert_ok_rows)
                for op in final_op_by_key.values():
                    if op["mode"] == "upsert_first_failed":
                        conn.execute(first_failed_sql, next(failures))
                    elif op["mode"] != "update_failed_attempt_only":
                        conn.execute(success_sql, next(successes))
            elif first_failed_rows:
                conn.executemany(first_failed_sql, first_failed_rows)
            elif upsert_ok_rows:
                conn.executemany(success_sql, upsert_ok_rows)

            if checkpoint is not None:
                progress = v4_checkpoint.advance(conn, checkpoint, state, chunk_items, utc_now_iso())

            # Optional test hook for deterministic in-chunk rollback verification
            if inject_error_hook is not None:
                inject_error_hook(conn)

            conn.execute("COMMIT")
            store.record_v4_chunk_committed()
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            store._v4_ensured_totals_profiles.discard(profile_id)
            if m2_release is not None:
                store._v4_ensured_releases.discard((profile_id, m2_release.release_id))
            raise

    ledger_wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 3)
    ledger_cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 3)

    # Periodic PASSIVE WAL checkpoints run strictly OUTSIDE write-chunk timing (or deferred between chunks).
    wal_checkpoint_info = (
        None
        if defer_wal_checkpoint
        else store.maybe_checkpoint_wal(mode="PASSIVE", advance_counter=False)
    )

    out_stats: dict[str, Any] = {
        **progress,
        "committedItems": len(chunk_items),
        "newGroupsCreated": new_groups_created,
        "newAliasesCreated": new_aliases_created,
        "cleanedDynamicGroups": cleaned_dynamic_groups,
        "observationsAdded": obs_added_count,
        "observationsRemoved": obs_removed_count,
        "ledgerCommitWallMs": ledger_wall_ms,
        "ledgerCommitCpuMs": ledger_cpu_ms,
    }
    if wal_checkpoint_info is not None:
        out_stats["walCheckpoint"] = wal_checkpoint_info
    return out_stats


def commit_v4_chunk(
    store: ProductIntelStore,
    *,
    profile_id: str,
    profile_version: int,
    items: list[dict[str, Any]],
    m2_release: CompiledM2Release | None = None,
    compact_trace: bool = False,
    seed_declared_groups: bool = False,
    max_chunk_size: int = DEFAULT_MAX_CHUNK_SIZE,
    inject_error_hook: Callable[[sqlite3.Connection], None] | None = None,
    allow_maintenance_job_id: str | None = None,
    defer_wal_checkpoint: bool = False,
    checkpoint: v4_checkpoint.Checkpoint | None = None,
) -> dict[str, Any]:
    """Commit V4 grouped items to SQLite in atomic chunks of at most `max_chunk_size` (default 32).

    Each element in `items` is a dict:
        {
            "result": <v4 item_result dict after apply_v4_m2_grouping>,
            "fieldTexts": <dict[str, str] bound fields>,
            "images": <list[str]>,
            "inputText": <optional str>,
            "sourceRevision": <optional str>,
            "itemKey": <optional str>,
        }
    """
    if checkpoint is None and not items and not (seed_declared_groups and m2_release is not None):
        return {
            "committedItems": 0,
            "newGroupsCreated": 0,
            "newAliasesCreated": 0,
            "cleanedDynamicGroups": 0,
            "observationsAdded": 0,
            "observationsRemoved": 0,
            "ledgerCommitWallMs": 0.0,
            "ledgerCommitCpuMs": 0.0,
        }

    cap = min(DEFAULT_MAX_CHUNK_SIZE, max(1, int(max_chunk_size)))
    if checkpoint is not None and (len(checkpoint.positions) > cap or len(items) > cap):
        raise ValueError("Cannot split a checkpoint")
    if not items or checkpoint is not None:
        return _commit_single_chunk(
            store,
            profile_id=profile_id,
            profile_version=profile_version,
            chunk_items=list(items),
            checkpoint=checkpoint,
            m2_release=m2_release,
            compact_trace=compact_trace,
            seed_declared_groups=seed_declared_groups,
            inject_error_hook=inject_error_hook,
            allow_maintenance_job_id=allow_maintenance_job_id,
            defer_wal_checkpoint=defer_wal_checkpoint,
        )

    agg = {
        "committedItems": 0,
        "newGroupsCreated": 0,
        "newAliasesCreated": 0,
        "cleanedDynamicGroups": 0,
        "observationsAdded": 0,
        "observationsRemoved": 0,
        "ledgerCommitWallMs": 0.0,
        "ledgerCommitCpuMs": 0.0,
    }
    checkpoints: list[dict[str, Any]] = []
    first = True
    for offset in range(0, len(items), cap):
        sub = items[offset : offset + cap]
        res = _commit_single_chunk(
            store,
            profile_id=profile_id,
            profile_version=profile_version,
            chunk_items=sub,
            m2_release=m2_release,
            compact_trace=compact_trace,
            seed_declared_groups=(seed_declared_groups and first),
            inject_error_hook=inject_error_hook,
            allow_maintenance_job_id=allow_maintenance_job_id,
            defer_wal_checkpoint=defer_wal_checkpoint,
        )
        first = False
        for k in (
            "committedItems",
            "newGroupsCreated",
            "newAliasesCreated",
            "cleanedDynamicGroups",
            "observationsAdded",
            "observationsRemoved",
        ):
            agg[k] += int(res[k])
        agg["ledgerCommitWallMs"] = round(agg["ledgerCommitWallMs"] + float(res["ledgerCommitWallMs"]), 3)
        agg["ledgerCommitCpuMs"] = round(agg["ledgerCommitCpuMs"] + float(res["ledgerCommitCpuMs"]), 3)
        if "walCheckpoint" in res:
            checkpoints.append(res["walCheckpoint"])
    if checkpoints:
        agg["walCheckpoints"] = checkpoints
    return agg
