"""V4 M2 scale benchmark & pre-seeded database utilities (S3 tiers, S5 FastAPI pagination, WAL/GC).

Implements M2 design §7.2 & §7.3 without adding external dependencies or hardcoding
domain vocabulary:
- `v4_gc_frozen_scope`: freezes immutable compiled profile/lexicon objects out of Gen-2 GC scans.
- `collect_runtime_environment`: records CPU, Python, SQLite, storage, and WAL settings.
- `seed_v4_scale_groups_db`: tops up an independent benchmark SQLite DB to a target group count
  (e.g. 10k / 50k / 100k / 200k) with fixed seed, realistic observation/alias/hot-group/pending
  distributions, and synchronized `pi_v4_group_totals`.
- `measure_s5_pagination_fastapi`: runs actual ASGI FastAPI `/desktop/product-intel/groups`
  requests through full serialized response bytes across all §7.3 page types, verifying ordering,
  complete aliases (zero truncation), exact totals, and materialized V4 `hitCount`.
- `run_s3_tier_benchmark_v4`: benchmarks fixed 32-record chunks across ~10k, 50k, 100k, and 200k
  actual groups for 4 workloads (`new_keys`, `hits`, `hot_group`, `rewrite`), computing p50/p95/max,
  over-limit counts, OLS slopes, and `EXPLAIN QUERY PLAN`.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

from fastapi import FastAPI
import httpx

from backend.product_intel_routes import create_product_intel_router
from geefox_actuator.models.events import utc_now_iso
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore, alias_differs_from_canon
from product_intel.v4_engine import finalize_and_persist_v4_chunk
from product_intel.v4_m2_release import (
    CompiledM2Release,
    build_base_m2_release_from_lexicon,
    build_natural_key_and_group_code,
    load_m2_release,
)
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    CompiledV4Profile,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    k = (len(ordered) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(k))
    hi = min(len(ordered) - 1, int(math.ceil(k)))
    if lo == hi:
        return round(float(ordered[lo]), 3)
    frac = k - lo
    return round(float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac), 3)


def _summarize_ms(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "min": 0.0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "min": round(float(min(values)), 3),
        "mean": round(float(sum(values) / len(values)), 3),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
        "p99": _percentile(values, 99.0),
        "max": round(float(max(values)), 3),
    }


def _ols_slope(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 2 or len(ys) != n:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 1e-12:
        return 0.0
    return float(num / den)


@contextmanager
def v4_gc_frozen_scope() -> Iterator[None]:
    """Freeze long-lived immutable compiled V4 profile/lexicon graphs out of Gen-2 GC scans."""
    did_freeze = False
    if hasattr(gc, "freeze"):
        gc.collect()
        gc.freeze()
        did_freeze = True
    try:
        yield
    finally:
        if did_freeze and hasattr(gc, "unfreeze"):
            gc.unfreeze()


def collect_runtime_environment(store: ProductIntelStore | None = None, path_hint: Path | None = None) -> dict[str, Any]:
    """Collect CPU, Python, SQLite, OS, storage, and WAL metadata per M2 design §7.2/§7.3."""
    cpu_model = platform.processor() or ""
    try:
        proc = subprocess.run(["lscpu"], capture_output=True, text=True, timeout=3, check=False)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("Model name:"):
                    cpu_model = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass

    storage_info: dict[str, Any] = {}
    target_p = store.db_path if store is not None else (path_hint or Path.cwd())
    try:
        proc_df = subprocess.run(["df", "-T", str(target_p.parent if target_p.is_file() else target_p)], capture_output=True, text=True, timeout=3, check=False)
        lines = [ln.strip() for ln in proc_df.stdout.splitlines() if ln.strip()]
        if len(lines) >= 2:
            parts = lines[-1].split()
            if len(parts) >= 7:
                storage_info = {
                    "filesystem": parts[0],
                    "fsType": parts[1],
                    "mountPoint": parts[6],
                }
    except Exception:
        pass

    out: dict[str, Any] = {
        "cpuModel": cpu_model or platform.machine(),
        "architecture": platform.machine(),
        "cpuCount": os.cpu_count() or 1,
        "pythonVersion": sys.version.split()[0],
        "sqliteVersion": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "storage": storage_info,
    }
    if store is not None:
        out["sqliteWal"] = store.get_sqlite_wal_config()
    return out


def _sync_v4_group_totals_conn(conn: sqlite3.Connection, profile_id: str, now: str) -> None:
    conn.execute("DELETE FROM pi_v4_group_totals WHERE profile_id = ?", (profile_id,))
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


def seed_v4_scale_groups_db(
    store: ProductIntelStore,
    *,
    profile_id: str,
    target_groups: int,
    seed: int = 20261213,
    release_id: str | None = None,
    hot_alias_count: int = 48,
    hot_obs_count: int = 4000,
) -> dict[str, Any]:
    """Top up an independent benchmark SQLite DB to `target_groups` actual non-merged groups.

    Preserves realistic distributions across open/scoped/coarse attributes, ~2% pending groups,
    hot alias groups with high hit_count and full alias sets, WITHOUT ROWID observations,
    and synchronized `pi_v4_group_totals`.
    """
    t0 = time.perf_counter()
    rng = random.Random(int(seed))
    now = utc_now_iso()
    target = max(1, int(target_groups))

    with store._lock:
        conn = store.get_v4_writer_conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Ensure profile exists and carries an active_release_id so V4 fast paths are exercised
            prow = conn.execute("SELECT id, active_release_id FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prow is None:
                raise KeyError(f"Profile '{profile_id}' not found in {store.db_path}")
            eff_rel = release_id or str(prow["active_release_id"] or "") or f"rel_scale_seed_{seed}"
            if not prow["active_release_id"]:
                conn.execute(
                    "UPDATE pi_profiles SET active_release_id = ?, updated_at = ? WHERE id = ?",
                    (eff_rel, now, profile_id),
                )

            existing_non_merged = int(
                conn.execute(
                    "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged'",
                    (profile_id,),
                ).fetchone()[0]
            )
            existing_attrs = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT code FROM pi_attributes WHERE profile_id = ? AND enabled = 1 ORDER BY code ASC",
                    (profile_id,),
                ).fetchall()
            ]
            # Derive attribute roles dynamically from profile config (zero hardcoded domain words)
            scoped_attr_rows = conn.execute(
                "SELECT DISTINCT code, scope_attr_codes_json FROM pi_attributes WHERE profile_id = ? AND enabled = 1",
                (profile_id,),
            ).fetchall()
            scoped_attr = next(
                (str(r[0]) for r in scoped_attr_rows if r[1] and r[1] not in ("[]", "")),
                existing_attrs[0] if existing_attrs else "attr_scoped",
            )
            open_attr_rows = conn.execute(
                "SELECT DISTINCT code FROM pi_attributes WHERE profile_id = ? AND enabled = 1 AND (grouping_mode = 'none' OR extraction_strategy = 'raw_only' OR value_type IN ('numeric', 'composite')) ORDER BY code ASC",
                (profile_id,),
            ).fetchall()
            open_attrs = [str(r[0]) for r in open_attr_rows if str(r[0]) != scoped_attr]
            primary_open_attr = (
                "model_code"
                if "model_code" in existing_attrs
                else (open_attrs[0] if open_attrs else (existing_attrs[1] if len(existing_attrs) > 1 else "attr_open"))
            )
            other_attrs = [a for a in existing_attrs if a not in (primary_open_attr, scoped_attr, "category")]
            if not other_attrs:
                other_attrs = ["attr_misc_a", "attr_misc_b"]

            needed = max(0, target - existing_non_merged)
            # Determine starting numeric sequence so repeated top-ups (10k -> 50k -> 100k -> 200k) never collide
            seed_seq_row = conn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND id LIKE 'grp_sd_%'",
                (profile_id,),
            ).fetchone()
            seq_start = int(seed_seq_row[0]) if seed_seq_row is not None else 0

            # Build 200 deterministic scope buckets for the scoped attribute
            existing_scopes = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT scope_key FROM pi_attr_groups WHERE profile_id = ? AND scope_key != '' ORDER BY scope_key ASC LIMIT 200",
                    (profile_id,),
                ).fetchall()
            ]
            scope_pool = list(existing_scopes)
            s_idx = 0
            while len(scope_pool) < 200:
                cand_sk = f"parent:scope_{s_idx:03d}"
                if cand_sk not in scope_pool:
                    scope_pool.append(cand_sk)
                s_idx += 1

            # Ensure one deterministic hot alias group exists (for S5 hotAliasPage & S3 hot_group!)
            hot_gid = "grp_sd_hot_main"
            hot_exists = conn.execute("SELECT id FROM pi_attr_groups WHERE id = ?", (hot_gid,)).fetchone()
            added_groups = 0
            if hot_exists is None and needed > 0:
                hot_attr = other_attrs[0]
                hot_nk, hot_gcode = build_natural_key_and_group_code(
                    attr_code=hot_attr,
                    ordered_parents=(),
                    value_type="concept",
                    canonical_payload="hot_seed_main",
                )
                conn.execute(
                    """
                    INSERT INTO pi_attr_groups (
                        id, profile_id, attr_code, scope_key, group_code, canonical_name,
                        status, hit_count, natural_key_json, value_type, target_concept_id,
                        declared_in_release_id, version, created_at, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, 'active', ?, ?, 'concept', ?, ?, 1, ?, ?)
                    """,
                    (hot_gid, profile_id, hot_attr, hot_gcode, "HOT_CANON_MAIN", hot_obs_count, hot_nk, "hot_seed_main", eff_rel, now, now),
                )
                hot_alias_rows = []
                hot_aids = []
                base_per_alias = max(1, hot_obs_count // max(1, hot_alias_count))
                for ai in range(hot_alias_count):
                    aid = f"als_sd_hot_main_{ai:03d}"
                    hot_aids.append(aid)
                    ahits = hot_obs_count - base_per_alias * (hot_alias_count - 1) if ai == 0 else base_per_alias
                    raw_a = f"HOT_ALIAS_MAIN_{ai:03d}_V{ai % 7}"
                    hot_alias_rows.append(
                        (aid, profile_id, hot_attr, "", hot_gid, raw_a, raw_a.lower(), "v4_m2", ahits, now, None, "official", eff_rel, now)
                    )
                conn.executemany(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at,
                        rule_id, rule_kind, declared_in_release_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    hot_alias_rows,
                )
                # Populate realistic WITHOUT ROWID observations on the hot group's aliases
                hot_obs_rows = []
                obs_idx = 0
                for ai, aid in enumerate(hot_aids):
                    ahits = hot_obs_count - base_per_alias * (hot_alias_count - 1) if ai == 0 else base_per_alias
                    for _ in range(ahits):
                        hot_obs_rows.append(
                            (profile_id, f"seed_hot:rec_{obs_idx:07d}", hot_attr, "", aid, "text", now)
                        )
                        obs_idx += 1
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO pi_item_observations (
                        profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    hot_obs_rows,
                )
                added_groups += 1
                needed -= 1

            # Bulk insert remaining synthetic groups in chunks of 5,000 for speed & bounded RAM
            batch_g: list[tuple[Any, ...]] = []
            batch_a: list[tuple[Any, ...]] = []
            batch_o: list[tuple[Any, ...]] = []
            for offset_i in range(needed):
                seq = seq_start + offset_i + 1
                r = rng.random()
                if r < 0.78:
                    ac = primary_open_attr
                    sk = ""
                    vtype = "exact_open"
                    cname = f"CODE-{seq:07d}-G{seq % 97:02d}"
                    parents: tuple[tuple[str, str], ...] = ()
                elif r < 0.90:
                    ac = scoped_attr
                    sk = scope_pool[seq % len(scope_pool)]
                    vtype = "concept"
                    cname = f"LINE-{seq:07d}-S{seq % 31:02d}"
                    p_parts = sk.split(":", 1)
                    parents = ((p_parts[0], p_parts[1]),) if len(p_parts) == 2 else ()
                else:
                    ac = other_attrs[seq % len(other_attrs)]
                    sk = ""
                    vtype = "concept"
                    cname = f"TERM-{seq:07d}-T{seq % 53:02d}"
                    parents = ()

                st = "pending" if (seq % 50 == 0) else "active"
                if st == "pending":
                    vtype = "pending_oov"
                nk_json, gcode = build_natural_key_and_group_code(
                    attr_code=ac,
                    ordered_parents=parents,
                    value_type=vtype,
                    canonical_payload=cname,
                )
                gid = f"grp_sd_{seq:08d}"
                hits = 1 if (seq % 4 != 0) else (2 + (seq % 5))
                has_extra_g = 1 if (seq % 5 == 0) else 0
                batch_g.append(
                    (
                        gid,
                        profile_id,
                        ac,
                        sk,
                        gcode,
                        cname,
                        st,
                        hits,
                        nk_json,
                        vtype,
                        None,
                        eff_rel if st == "active" else None,
                        has_extra_g,
                        now,
                        now,
                    )
                )
                aid0 = f"als_sd_{seq:08d}_0"
                norm0 = cname.lower()
                diff0 = alias_differs_from_canon(cname, norm0, cname)
                batch_a.append(
                    (aid0, profile_id, ac, sk, gid, cname, norm0, "v4_m2", hits, now, None, "open_syntax" if vtype == "exact_open" else "official", None, diff0, now)
                )
                # Add a second alias on 20% of groups so alias multiplicity is realistic
                if seq % 5 == 0:
                    aid1 = f"als_sd_{seq:08d}_1"
                    alt_raw = f"{cname}_ALT"
                    batch_a.append(
                        (aid1, profile_id, ac, sk, gid, alt_raw, alt_raw.lower(), "v4_m2", 0, now, None, "synonym", None, 1, now)
                    )
                # Populate observations for a realistic sample of seeded groups (keeping DB size & obs density realistic)
                if seq % 2 == 0:
                    batch_o.append((profile_id, f"seed:rec_{seq:08d}", ac, sk, aid0, "text", now))

                if len(batch_g) >= 5000:
                    conn.executemany(
                        """
                        INSERT INTO pi_attr_groups (
                            id, profile_id, attr_code, scope_key, group_code, canonical_name,
                            status, hit_count, natural_key_json, value_type, target_concept_id,
                            declared_in_release_id, has_extra_alias, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        batch_g,
                    )
                    conn.executemany(
                        """
                        INSERT INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, hit_count, last_hit_at,
                            rule_id, rule_kind, declared_in_release_id, differs_from_canon, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch_a,
                    )
                    if batch_o:
                        conn.executemany(
                            """
                            INSERT OR REPLACE INTO pi_item_observations (
                                profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            batch_o,
                        )
                    added_groups += len(batch_g)
                    batch_g.clear()
                    batch_a.clear()
                    batch_o.clear()

            if batch_g:
                conn.executemany(
                    """
                    INSERT INTO pi_attr_groups (
                        id, profile_id, attr_code, scope_key, group_code, canonical_name,
                        status, hit_count, natural_key_json, value_type, target_concept_id,
                        declared_in_release_id, has_extra_alias, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    batch_g,
                )
                conn.executemany(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at,
                        rule_id, rule_kind, declared_in_release_id, differs_from_canon, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch_a,
                )
                if batch_o:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO pi_item_observations (
                            profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch_o,
                    )
                added_groups += len(batch_g)

            _sync_v4_group_totals_conn(conn, profile_id, now)
            store._v4_ensured_totals_profiles.add(profile_id)
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    cp = store.checkpoint_wal(mode="TRUNCATE")

    with closing(store._open_readonly_conn()) as rconn:
        groups_after = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged'",
                (profile_id,),
            ).fetchone()[0]
        )
        aliases_after = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_aliases WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()[0]
        )
        obs_after = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_item_observations WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()[0]
        )
        pending_after = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status = 'pending'",
                (profile_id,),
            ).fetchone()[0]
        )
        hot_row = rconn.execute(
            """
            SELECT g.id, g.attr_code, g.scope_key, g.group_code, g.hit_count, COUNT(a.id) AS alias_cnt
            FROM pi_attr_groups g
            JOIN pi_attr_aliases a ON a.group_id = g.id
            WHERE g.profile_id = ? AND g.status != 'merged'
            GROUP BY g.id
            ORDER BY alias_cnt DESC, g.hit_count DESC
            LIMIT 1
            """,
            (profile_id,),
        ).fetchone()
        top_scope = rconn.execute(
            """
            SELECT scope_key, COUNT(*) AS cnt
            FROM pi_attr_groups
            WHERE profile_id = ? AND scope_key != '' AND status != 'merged'
            GROUP BY scope_key
            ORDER BY cnt DESC, scope_key ASC
            LIMIT 1
            """,
            (profile_id,),
        ).fetchone()

    db_size = store.db_path.stat().st_size if store.db_path.is_file() else 0
    return {
        "seed": int(seed),
        "targetGroups": target,
        "groupsBefore": existing_non_merged,
        "groupsAdded": added_groups,
        "groupsAfter": groups_after,
        "aliasesAfter": aliases_after,
        "observationsAfter": obs_after,
        "pendingGroups": pending_after,
        "hotGroup": {
            "groupId": str(hot_row["id"]) if hot_row else None,
            "attrCode": str(hot_row["attr_code"]) if hot_row else None,
            "scopeKey": str(hot_row["scope_key"]) if hot_row else None,
            "hitCount": int(hot_row["hit_count"]) if hot_row else 0,
            "aliasCount": int(hot_row["alias_cnt"]) if hot_row else 0,
        },
        "largestScopeKey": str(top_scope["scope_key"]) if top_scope else "",
        "largestScopeCount": int(top_scope["cnt"]) if top_scope else 0,
        "dbSizeBytes": db_size,
        "seedWallSec": round(time.perf_counter() - t0, 3),
        "checkpoint": cp,
    }


def collect_s3_explain_query_plans(store: ProductIntelStore, profile_id: str) -> dict[str, list[str]]:
    """Collect live SQLite EXPLAIN QUERY PLAN outputs for all S3 ledger hot-path queries."""
    queries = [
        (
            "pi_items_batch_lookup",
            "SELECT id, item_key, status, groups_json, last_success_release_id FROM pi_items "
            "WHERE profile_id = ? AND item_key IS NOT NULL AND item_key != '' AND item_key IN ('k1','k2')",
            (profile_id,),
        ),
        (
            "pi_item_observations_batch_lookup",
            "SELECT item_key, attr_code, scope_key, alias_id, source FROM pi_item_observations "
            "WHERE profile_id = ? AND item_key IN ('k1','k2')",
            (profile_id,),
        ),
        (
            "pi_attr_groups_unique_lookup",
            "SELECT id, attr_code, scope_key, group_code, status, natural_key_json, declared_in_release_id "
            "FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code IN ('g1','g2')",
            (profile_id, "attr_a", ""),
        ),
        (
            "pi_attr_aliases_unique_lookup",
            "SELECT id, attr_code, scope_key, normalized_alias, group_id, rule_id, rule_kind "
            "FROM pi_attr_aliases WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias IN ('a1','a2')",
            (profile_id, "attr_a", ""),
        ),
        (
            "pi_attr_groups_dynamic_cleanup",
            "SELECT g.id, g.attr_code, g.status FROM pi_attr_groups g "
            "WHERE g.id IN ('g1') AND g.hit_count = 0 AND g.declared_in_release_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM pi_item_observations o JOIN pi_attr_aliases a ON a.id = o.alias_id WHERE a.group_id = g.id) "
            "AND NOT EXISTS (SELECT 1 FROM pi_tree_nodes n WHERE n.route_group_id = g.id)",
            (),
        ),
        (
            "pi_attr_groups_fk_merged_into",
            "SELECT 1 FROM pi_attr_groups WHERE merged_into_group_id = ?",
            ("g1",),
        ),
    ]
    plans: dict[str, list[str]] = {}
    with closing(store._open_readonly_conn()) as conn:
        for name, sql, params in queries:
            plans[name] = [str(r["detail"]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
    return plans


def collect_s5_explain_query_plans(
    store: ProductIntelStore,
    profile_id: str,
    *,
    largest_attr: str,
    sample_scope: str,
) -> dict[str, list[str]]:
    """Collect live SQLite EXPLAIN QUERY PLAN outputs for all S5 pagination queries."""
    queries = [
        (
            "page_exclude_merged_deep_offset",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.status != 'merged' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 100000",
            (profile_id,),
        ),
        (
            "page_largest_attr_middle",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.attr_code = ? AND g.status != 'merged' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 50000",
            (profile_id, largest_attr),
        ),
        (
            "page_status_active",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.status = 'active' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 100000",
            (profile_id,),
        ),
        (
            "page_status_pending",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.status = 'pending' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 0",
            (profile_id,),
        ),
        (
            "page_scope_exclude_merged",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.scope_key = ? AND g.status != 'merged' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 0",
            (profile_id, sample_scope),
        ),
        (
            "page_scope_and_status_active",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.scope_key = ? AND g.status = 'active' AND g.status != 'merged' "
            "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT 50 OFFSET 0",
            (profile_id, sample_scope),
        ),
        (
            "page_aliases_ordered",
            "SELECT id, group_id, raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at "
            "FROM pi_attr_aliases WHERE group_id IN ('g1','g2') "
            "ORDER BY group_id ASC, hit_count DESC, created_at ASC, id ASC",
            (),
        ),
        (
            "total_v4_group_totals",
            "SELECT COALESCE(SUM(group_count), 0) AS cnt FROM pi_v4_group_totals "
            "WHERE profile_id = ? AND status != 'merged'",
            (profile_id,),
        ),
        (
            "query_q_groups_covering",
            "SELECT g.id FROM pi_attr_groups g WHERE g.profile_id = ? AND g.status != 'merged' "
            "AND (g.canonical_name LIKE ? OR g.group_code LIKE ?)",
            (profile_id, "%tok%", "%tok%"),
        ),
        (
            "query_q_aliases_covering",
            "SELECT group_id FROM pi_attr_aliases INDEXED BY idx_pi_aliases_extra_search "
            "WHERE profile_id = ? AND differs_from_canon = 1 "
            "AND (raw_alias LIKE ? OR normalized_alias LIKE ?)",
            (profile_id, "%tok%", "%tok%"),
        ),
    ]
    plans: dict[str, list[str]] = {}
    with closing(store._open_readonly_conn()) as conn:
        for name, sql, params in queries:
            plans[name] = [str(r["detail"]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()]
    return plans


async def measure_s5_pagination_fastapi(
    store: ProductIntelStore,
    profile_id: str,
    *,
    page_size: int = 50,
    trials: int = 10,
    budget_ms: float = 50.0,
    query_budget_ms: float = 200.0,
) -> dict[str, Any]:
    """Benchmark S5 pagination through the REAL FastAPI `/desktop/product-intel/groups` route.

    Measures full wall clock through ASGI routing, single-thread single-connection read-only
    transaction, single JSON serialization, and full HTTP response body receipt.
    """
    n_trials = max(1, int(trials))
    p_size = max(1, int(page_size))
    gc.collect()

    # Inspect DB metadata once (outside timed requests) to pick real offsets, hot group, scope, and high-freq q
    with closing(store._open_readonly_conn()) as rconn:
        attr_rows = rconn.execute(
            "SELECT attr_code, COUNT(*) AS cnt FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged' GROUP BY attr_code ORDER BY cnt DESC, attr_code ASC",
            (profile_id,),
        ).fetchall()
        group_counts_by_attr = {str(r["attr_code"]): int(r["cnt"]) for r in attr_rows}
        final_group_count = sum(group_counts_by_attr.values())
        active_count = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status = 'active'",
                (profile_id,),
            ).fetchone()[0]
        )
        pending_count = int(
            rconn.execute(
                "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status = 'pending'",
                (profile_id,),
            ).fetchone()[0]
        )
        hot_row = rconn.execute(
            """
            SELECT g.id, g.attr_code, g.scope_key, g.group_code, g.hit_count, COUNT(a.id) AS alias_cnt
            FROM pi_attr_groups g
            JOIN pi_attr_aliases a ON a.group_id = g.id
            WHERE g.profile_id = ? AND g.status != 'merged'
            GROUP BY g.id
            ORDER BY alias_cnt DESC, g.hit_count DESC, g.attr_code ASC, g.scope_key ASC, g.group_code ASC
            LIMIT 1
            """,
            (profile_id,),
        ).fetchone()
        hot_offset = 0
        hot_meta: dict[str, Any] = {}
        if hot_row is not None:
            pos = int(
                rconn.execute(
                    """
                    SELECT COUNT(*) FROM pi_attr_groups g
                    WHERE g.profile_id = ? AND g.status != 'merged'
                      AND (
                          g.attr_code < ?
                          OR (g.attr_code = ? AND g.scope_key < ?)
                          OR (g.attr_code = ? AND g.scope_key = ? AND g.group_code < ?)
                          OR (g.attr_code = ? AND g.scope_key = ? AND g.group_code = ? AND g.id < ?)
                      )
                    """,
                    (
                        profile_id,
                        hot_row["attr_code"],
                        hot_row["attr_code"],
                        hot_row["scope_key"],
                        hot_row["attr_code"],
                        hot_row["scope_key"],
                        hot_row["group_code"],
                        hot_row["attr_code"],
                        hot_row["scope_key"],
                        hot_row["group_code"],
                        hot_row["id"],
                    ),
                ).fetchone()[0]
            )
            hot_offset = (pos // p_size) * p_size
            hot_meta = {
                "groupId": str(hot_row["id"]),
                "attrCode": str(hot_row["attr_code"]),
                "hitCount": int(hot_row["hit_count"]),
                "aliasCount": int(hot_row["alias_cnt"]),
                "position": pos,
                "pageOffset": hot_offset,
            }

        scope_row = rconn.execute(
            """
            SELECT scope_key, COUNT(*) AS cnt
            FROM pi_attr_groups
            WHERE profile_id = ? AND scope_key != '' AND status != 'merged'
            GROUP BY scope_key
            ORDER BY cnt DESC, scope_key ASC
            LIMIT 1
            """,
            (profile_id,),
        ).fetchone()
        sample_scope = str(scope_row["scope_key"]) if scope_row is not None else ""

        # Deterministically pick a genuine high-frequency substring present in this DB
        hi_q_candidates = ["G01", "000", "01", "10", "a"]
        high_freq_q = "00"
        for cand in hi_q_candidates:
            like_c = f"%{cand}%"
            cnt_c = int(
                rconn.execute(
                    "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged' AND canonical_name LIKE ?",
                    (profile_id, like_c),
                ).fetchone()[0]
            )
            if cnt_c >= min(500, max(1, final_group_count // 100)):
                high_freq_q = cand
                break

    # Mount the REAL Product Hub FastAPI router backed by `store`
    svc = ProductIntelService.__new__(ProductIntelService)
    svc.store = store
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    app.middleware_stack = app.build_middleware_stack()

    def _verify_page_integrity(
        params_dict: dict[str, Any],
        body: dict[str, Any],
        *,
        expect_group_id: str | None = None,
    ) -> dict[str, Any]:
        groups = body.get("groups") or []
        keys = [(g["attrCode"], g["scopeKey"], g["groupCode"], g["id"]) for g in groups]
        order_ok = keys == sorted(keys)

        gids = [str(g["id"]) for g in groups]
        full_aliases_ok = True
        hit_counts_ok = True
        total_aliases_returned = sum(len(g.get("aliases") or []) for g in groups)
        with closing(store._open_readonly_conn()) as vconn:
            if gids:
                ph = ",".join("?" for _ in gids)
                db_alias_cnts = {
                    str(r[0]): int(r[1])
                    for r in vconn.execute(
                        f"SELECT group_id, COUNT(*) FROM pi_attr_aliases WHERE group_id IN ({ph}) GROUP BY group_id",
                        gids,
                    ).fetchall()
                }
                db_hits = {
                    str(r[0]): int(r[1] or 0)
                    for r in vconn.execute(
                        f"SELECT id, hit_count FROM pi_attr_groups WHERE id IN ({ph})",
                        gids,
                    ).fetchall()
                }
                for g in groups:
                    gid = str(g["id"])
                    if len(g.get("aliases") or []) != db_alias_cnts.get(gid, 0):
                        full_aliases_ok = False
                    if int(g.get("hitCount") or 0) != db_hits.get(gid, 0):
                        hit_counts_ok = False
                    # Verify alias sort order: (hitCount DESC, createdAt ASC, id ASC)
                    al_list = g.get("aliases") or []
                    al_keys = [(-int(a.get("hitCount") or 0), str(a.get("createdAt") or ""), str(a.get("id") or "")) for a in al_list]
                    if al_keys != sorted(al_keys):
                        order_ok = False

            # Verify exact total against independent SQL COUNT(*) (no shortcut)
            w_clauses = ["g.profile_id = ?"]
            w_params: list[Any] = [profile_id]
            if params_dict.get("attrCode"):
                w_clauses.append("g.attr_code = ?")
                w_params.append(params_dict["attrCode"])
            if "scopeKey" in params_dict and params_dict["scopeKey"] is not None:
                w_clauses.append("g.scope_key = ?")
                w_params.append(params_dict["scopeKey"])
            if params_dict.get("status"):
                w_clauses.append("g.status = ?")
                w_params.append(params_dict["status"])
            elif params_dict.get("excludeMerged"):
                w_clauses.append("g.status != 'merged'")
            q_s = str(params_dict.get("q") or "").strip()
            if q_s:
                lk = f"%{q_s}%"
                w_clauses.append(
                    "(g.canonical_name LIKE ? OR g.group_code LIKE ? OR EXISTS ("
                    "SELECT 1 FROM pi_attr_aliases a WHERE a.group_id = g.id AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)))"
                )
                w_params.extend((lk, lk, lk, lk))
            gt_total = int(
                vconn.execute(
                    f"SELECT COUNT(*) FROM pi_attr_groups g WHERE {' AND '.join(w_clauses)}",
                    w_params,
                ).fetchone()[0]
            )
            exact_total_ok = int(body.get("total", -1)) == gt_total

        contains_expected = True if not expect_group_id else (expect_group_id in gids)
        return {
            "verifiedOrder": order_ok,
            "verifiedFullAliases": full_aliases_ok,
            "verifiedExactTotal": exact_total_ok,
            "verifiedHitCounts": hit_counts_ok,
            "verifiedExpectedGroup": contains_expected,
            "returnedAliasesTotal": total_aliases_returned,
            "groundTruthTotal": gt_total,
        }

    async def _bench_route(
        client: httpx.AsyncClient,
        name: str,
        params_dict: dict[str, Any],
        *,
        expect_group_id: str | None = None,
        case_budget_ms: float = 50.0,
    ) -> dict[str, Any]:
        wall_ms_all: list[float] = []
        cpu_ms_all: list[float] = []
        last_body: dict[str, Any] = {}
        last_bytes = 0
        for _ in range(n_trials):
            t_w0 = time.perf_counter()
            t_c0 = time.process_time()
            resp = await client.get("/desktop/product-intel/groups", params=params_dict)
            raw_bytes = resp.content
            t_w1 = time.perf_counter()
            t_c1 = time.process_time()
            if resp.status_code != 200:
                raise RuntimeError(f"S5 route {name} returned HTTP {resp.status_code}: {resp.text[:200]}")
            wall_ms_all.append((t_w1 - t_w0) * 1000.0)
            cpu_ms_all.append((t_c1 - t_c0) * 1000.0)
            last_bytes = len(raw_bytes)
            last_body = json.loads(raw_bytes)

        verif = _verify_page_integrity(params_dict, last_body, expect_group_id=expect_group_id)
        if not (verif["verifiedOrder"] and verif["verifiedFullAliases"] and verif["verifiedExactTotal"] and verif["verifiedHitCounts"] and verif["verifiedExpectedGroup"]):
            raise RuntimeError(f"S5 integrity check failed for {name}: {verif}")

        cold_ms = round(wall_ms_all[0], 3)
        warm_wall = wall_ms_all[1:] if len(wall_ms_all) > 1 else wall_ms_all
        warm_cpu = cpu_ms_all[1:] if len(cpu_ms_all) > 1 else cpu_ms_all
        warm_summary = _summarize_ms(warm_wall)
        over_warm_trials = sum(1 for x in warm_wall if x > case_budget_ms)
        warm_max = float(warm_summary["max"])
        return {
            "params": params_dict,
            "trials": n_trials,
            "budgetMs": float(case_budget_ms),
            "returnedGroups": len(last_body.get("groups") or []),
            "reportedTotal": int(last_body.get("total") or 0),
            "responseBytes": last_bytes,
            "coldWallMs": cold_ms,
            "warmWallMs": warm_summary,
            "warmCpuMs": _summarize_ms(warm_cpu),
            "overBudgetWarmTrials": over_warm_trials,
            "withinBudgetWarmMax": warm_max <= case_budget_ms,
            "deltaFromBudgetMs": round(warm_max - case_budget_ms, 3),
            **verif,
        }

    mid_offset = max(0, (final_group_count // 2) - (p_size // 2))
    tail_offset = max(0, final_group_count - p_size)
    top_attr = next(iter(group_counts_by_attr.keys()), "")
    top_attr_cnt = group_counts_by_attr.get(top_attr, 0)
    active_mid = max(0, (active_count // 2) - (p_size // 2))

    case_specs: list[tuple[str, dict[str, Any], str | None]] = [
        ("firstPage", {"profileId": profile_id, "excludeMerged": "true", "limit": p_size, "offset": 0}, None),
        ("middlePage", {"profileId": profile_id, "excludeMerged": "true", "limit": p_size, "offset": mid_offset}, None),
        ("tailPage", {"profileId": profile_id, "excludeMerged": "true", "limit": p_size, "offset": tail_offset}, None),
    ]
    if top_attr:
        case_specs.append(
            ("largestAttrFirstPage", {"profileId": profile_id, "attrCode": top_attr, "excludeMerged": "true", "limit": p_size, "offset": 0}, None)
        )
        case_specs.append(
            (
                "largestAttrMiddlePage",
                {
                    "profileId": profile_id,
                    "attrCode": top_attr,
                    "excludeMerged": "true",
                    "limit": p_size,
                    "offset": max(0, (top_attr_cnt // 2) - (p_size // 2)),
                },
                None,
            )
        )
    if hot_meta.get("groupId"):
        case_specs.append(
            (
                "hotAliasPage",
                {"profileId": profile_id, "excludeMerged": "true", "limit": p_size, "offset": hot_offset},
                hot_meta["groupId"],
            )
        )
    if sample_scope:
        case_specs.append(
            ("scopeFilterPage", {"profileId": profile_id, "scopeKey": sample_scope, "excludeMerged": "true", "limit": p_size, "offset": 0}, None)
        )
    case_specs.append(
        ("statusActivePage", {"profileId": profile_id, "status": "active", "limit": p_size, "offset": active_mid}, None)
    )
    case_specs.append(
        ("statusPendingPage", {"profileId": profile_id, "status": "pending", "limit": p_size, "offset": 0}, None)
    )
    if sample_scope:
        case_specs.append(
            ("scopeAndStatusPage", {"profileId": profile_id, "scopeKey": sample_scope, "status": "active", "limit": p_size, "offset": 0}, None)
        )
    case_specs.append(
        ("queryZeroHit", {"profileId": profile_id, "excludeMerged": "true", "q": "__no_such_token_99999__", "limit": p_size, "offset": 0}, None)
    )
    case_specs.append(
        ("queryHighFreq", {"profileId": profile_id, "excludeMerged": "true", "q": high_freq_q, "limit": p_size, "offset": 0}, None)
    )
    case_specs.append(
        ("querySingleCharHighHit", {"profileId": profile_id, "excludeMerged": "true", "q": "a", "limit": p_size, "offset": 0}, None)
    )
    if top_attr:
        case_specs.append(
            ("queryFilteredAttr", {"profileId": profile_id, "attrCode": top_attr, "excludeMerged": "true", "q": high_freq_q, "limit": p_size, "offset": 0}, None)
        )
    case_specs.append(
        ("queryFilteredStatus", {"profileId": profile_id, "status": "active", "q": "a", "limit": p_size, "offset": 0}, None)
    )

    cases: dict[str, Any] = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # One-time ASGI/httpx framework init via unrelated /settings (touches zero groups/aliases),
        # then drain RO pool so the first timed /groups request hits a truly cold SQLite connection.
        await client.get("/desktop/product-intel/settings")
        store._drain_ro_pool()
        for cname, cparams, exp_gid in case_specs:
            c_budget = float(query_budget_ms) if cparams.get("q") else float(budget_ms)
            cases[cname] = await _bench_route(
                client,
                cname,
                cparams,
                expect_group_id=exp_gid,
                case_budget_ms=c_budget,
            )

    over_budget_cases = [k for k, v in cases.items() if not v["withinBudgetWarmMax"]]
    non_q_over_budget = [k for k in over_budget_cases if not k.startswith("query")]
    plans = collect_s5_explain_query_plans(
        store,
        profile_id,
        largest_attr=top_attr or "model_code",
        sample_scope=sample_scope or "parent:scope_000",
    )

    return {
        "route": "GET /desktop/product-intel/groups",
        "finalGroupCount": final_group_count,
        "activeGroupCount": active_count,
        "pendingGroupCount": pending_count,
        "pageSize": p_size,
        "trialsPerCase": n_trials,
        "budgetMs": float(budget_ms),
        "queryBudgetMs": float(query_budget_ms),
        "hotGroupMeta": hot_meta,
        "sampleScopeKey": sample_scope,
        "highFreqQueryToken": high_freq_q,
        "cases": cases,
        "totalCases": len(cases),
        "overBudgetCaseCount": len(over_budget_cases),
        "overBudgetCases": over_budget_cases,
        "nonQueryOverBudgetCaseCount": len(non_q_over_budget),
        "allWithinBudgetWarmMax": len(over_budget_cases) == 0,
        "explainQueryPlans": plans,
    }


def _build_fixed_s3_chunk_entries(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release,
    workload: str,
    tier_idx: int,
    chunk_idx: int,
    chunk_size: int,
    rng: random.Random,
    hit_pool: list[dict[str, Any]],
    hot_target: dict[str, Any],
    rewrite_keys: list[str] | None,
) -> list[dict[str, Any]]:
    """Construct fixed-size, fixed-field-count, fixed-key-count M1-extracted entries for S3 tier tests.

    All 4 workloads share the exact same category, attribute slot count (6 attributes/item),
    and comparable text payload bytes so timings depend ONLY on DB scale & workload pattern.
    """
    # Dynamically resolve a valid non-terminal category and its brand/series/open/coarse attrs from profile + lexicon
    lex = m2_release.lexicon
    cat_name = next((c for c, br in compiled.branches_by_category.items() if not br.terminal), "")
    br = compiled.branches_by_category[cat_name]
    eff_codes = [str(a["code"]) for a in br.effective_attrs]

    entries: list[dict[str, Any]] = []
    for i in range(chunk_size):
        if workload == "rewrite" and rewrite_keys is not None and i < len(rewrite_keys):
            rec_id = rewrite_keys[i]
            ds = "s3_rw"
        else:
            rec_id = f"s3_t{tier_idx}_{workload}_c{chunk_idx:03d}_i{i:02d}"
            ds = "s3_bench"

        if workload == "hot_group":
            spec = hot_target
            mcode = hot_target["model_code"]
        elif workload == "hits":
            spec = hit_pool[(chunk_idx * chunk_size + i) % len(hit_pool)]
            mcode = spec["model_code"]
        elif workload == "rewrite":
            # Flip to a different existing concept & brand-new model_code so both obs DELETE+INSERT & dynamic 0-hit cleanup fire!
            spec = hit_pool[(chunk_idx * chunk_size + i + 7) % len(hit_pool)]
            mcode = f"RW-{tier_idx:02d}-{chunk_idx:03d}-{i:02d}-V2"
        else:
            # new_keys: fresh unseen model_code + fresh unseen pending OOV or open values
            spec = hit_pool[(chunk_idx * chunk_size + i) % len(hit_pool)]
            mcode = f"NK-{tier_idx:02d}-{chunk_idx:03d}-{i:02d}-{rng.randint(1000, 9999)}"

        attrs: dict[str, Any] = {}
        for code in eff_codes:
            if code == "brand" and spec.get("brand"):
                attrs["brand"] = {
                    "code": "brand",
                    "status": "ok",
                    "rawValue": spec["brand"]["label"],
                    "value": spec["brand"]["label"],
                    "conceptId": spec["brand"]["cid"],
                    "source": "structured",
                    "sourceField": "brand_name",
                    "span": spec["brand"]["label"],
                }
            elif code == "series" and spec.get("series"):
                attrs["series"] = {
                    "code": "series",
                    "status": "ok",
                    "rawValue": spec["series"]["label"],
                    "value": spec["series"]["label"],
                    "conceptId": spec["series"]["cid"],
                    "source": "text",
                    "sourceField": "title",
                    "span": spec["series"]["label"],
                }
            elif code == "model_code":
                attrs["model_code"] = {
                    "code": "model_code",
                    "status": "ok",
                    "rawValue": mcode,
                    "value": mcode,
                    "parsedValue": mcode,
                    "source": "structured",
                    "sourceField": "model_code",
                    "span": mcode,
                }
            elif code in spec.get("extra_concepts", {}):
                ec = spec["extra_concepts"][code]
                attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": ec["label"],
                    "value": ec["label"],
                    "conceptId": ec["cid"],
                    "source": "text",
                    "sourceField": "title",
                    "span": ec["label"],
                }
            elif code == "case_diameter_mm":
                diam = "40mm" if workload == "hot_group" else f"{34 + ((chunk_idx + i) % 10)}mm"
                attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": diam,
                    "value": diam,
                    "parsedValue": diam,
                    "source": "text",
                    "sourceField": "title",
                    "span": diam,
                }

        title_txt = " ".join(str(v.get("value") or "") for v in attrs.values() if isinstance(v, dict))
        content_hash = hashlib.sha256(f"{rec_id}:{title_txt}".encode("utf-8")).hexdigest()[:32]
        res = {
            "recordId": rec_id,
            "sourceDataset": ds,
            "status": "ok",
            "category": cat_name,
            "attributes": attrs,
            "groups": {},
            "oovEvidences": [],
            "matchedNodePath": [
                {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
                {"nodeId": br.node_id, "name": br.name, "depth": 1, "routeAttrCode": br.route_attr_code, "routeGroupName": br.route_canonical_name},
            ],
            "calls": {"calls9bText": 0, "calls9bVisual": 0, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
            "spanStats": {"checked": len(attrs), "directHit": len(attrs), "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "contentHash": content_hash,
            "latencyMs": 0.0,
            "trace": {"engine": "v4", "route": {"method": "cpu", "category": cat_name}, "extract": {}},
        }
        entries.append(
            {
                "result": res,
                "fieldTexts": {"title": title_txt, "model_code": mcode},
                "images": [],
                "binding": None,
                "sourceRevision": "s3_fixed_v1",
                "m1SemanticDigest": None,
            }
        )
    return entries


def _build_lexicon_sample_pool(compiled: CompiledV4Profile, m2_release: CompiledM2Release) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build deterministic concept pools purely from the loaded lexicon (zero hardcoded domain words)."""
    lex = m2_release.lexicon
    cat_name = next((c for c, br in compiled.branches_by_category.items() if not br.terminal), "")
    br = compiled.branches_by_category[cat_name]
    eff_codes = {str(a["code"]) for a in br.effective_attrs}

    brands: list[dict[str, str]] = []
    series_by_brand: dict[str, list[dict[str, str]]] = defaultdict(list)
    by_attr: dict[str, list[dict[str, str]]] = defaultdict(list)

    for cid, ent in sorted(lex.concepts.items()):
        if "brand" in ent.attributes and len(brands) < 60:
            brands.append({"cid": cid, "label": ent.canonical_label})
        if "series" in ent.attributes and ent.brand_scopes:
            b0 = ent.brand_scopes[0]
            if len(series_by_brand[b0]) < 10:
                series_by_brand[b0].append({"cid": cid, "label": ent.canonical_label})
        for ac in ent.attributes:
            if ac in eff_codes and ac not in ("brand", "series", "category", "model_code") and len(by_attr[ac]) < 24:
                if not ent.categories or cat_name in ent.categories:
                    by_attr[ac].append({"cid": cid, "label": ent.canonical_label})

    extra_attr_codes = [ac for ac, lst in sorted(by_attr.items()) if lst][:3]
    pool: list[dict[str, Any]] = []
    idx = 0
    for b in brands:
        slist = series_by_brand.get(b["cid"]) or []
        if not slist:
            continue
        for s in slist[:3]:
            extras = {
                ac: by_attr[ac][idx % len(by_attr[ac])]
                for ac in extra_attr_codes
            }
            pool.append(
                {
                    "brand": b,
                    "series": s,
                    "model_code": f"HIT-MC-{idx:04d}",
                    "extra_concepts": extras,
                }
            )
            idx += 1
            if len(pool) >= 64:
                break
        if len(pool) >= 64:
            break

    if not pool:
        raise RuntimeError("Failed to construct S3 benchmark concept pool from public lexicon.")
    return pool, pool[0]


async def run_s3_tier_benchmark_v4(
    *,
    work_dir: str | Path | None = None,
    keep_work_dir: bool = False,
    v4_profile_dir: str | Path | None = None,
    profile_bundle: dict[str, Any] | None = None,
    m2_release_path: str | Path | dict[str, Any] | CompiledM2Release | None = None,
    tiers: tuple[int, ...] | list[int] = (10_000, 50_000, 100_000, 200_000),
    chunks_per_workload: int = 20,
    chunk_size: int = 32,
    seed: int = 20261213,
    wal_synchronous: str = "FULL",
    checkpoint_interval_chunks: int = 6,
    run_s5_at_final_tier: bool = True,
    m3_checkpoints: bool = False,
    s5_page_size: int = 50,
    s5_trials: int = 10,
    include_chunks: bool = False,
) -> dict[str, Any]:
    """Run §7.3 S3 4-tier (~10k, 50k, 100k, 200k groups) × 4-workload benchmark (+ optional 200k S5)."""
    auto_temp = work_dir is None
    target_dir = (
        Path(tempfile.mkdtemp(prefix="pi_v4_s3_bench_"))
        if auto_temp
        else Path(work_dir).expanduser().resolve()
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    sorted_tiers = sorted({max(100, int(t)) for t in tiers})
    n_chunks = max(1, int(chunks_per_workload))
    c_size = max(1, int(chunk_size))

    store: ProductIntelStore | None = None
    try:
        store = ProductIntelStore(target_dir)
        store.configure_v4_writer(
            synchronous=wal_synchronous,
            checkpoint_interval_chunks=checkpoint_interval_chunks,
        )
        bundle = profile_bundle if profile_bundle is not None else load_v4_bundle_from_dir(v4_profile_dir or DEFAULT_V4_PROFILE_DIR)
        profile, compiled = import_v4_bundle_to_store(store, bundle, import_vocab=False)
        profile_id = profile["id"]

        if isinstance(m2_release_path, CompiledM2Release):
            compiled_m2 = m2_release_path
        elif m2_release_path is not None:
            compiled_m2 = load_m2_release(m2_release_path, profile=compiled)
        else:
            assert compiled.lexicon is not None
            compiled_m2 = build_base_m2_release_from_lexicon(compiled.lexicon, profile=compiled)

        # Ensure release is recorded once on profile
        finalize_and_persist_v4_chunk(
            compiled=compiled,
            extracted_entries=[],
            m2_release=compiled_m2,
            store=store,
            persist_result=True,
            compact_trace=True,
            seed_declared_groups=True,
        )

        hit_pool, hot_target = _build_lexicon_sample_pool(compiled, compiled_m2)
        rng = random.Random(int(seed))

        # Pre-seed the hit_pool groups & a baseline hot group with 500 observations (outside timed tiers)
        warmup_entries = _build_fixed_s3_chunk_entries(
            compiled=compiled,
            m2_release=compiled_m2,
            workload="hits",
            tier_idx=0,
            chunk_idx=0,
            chunk_size=min(len(hit_pool), 64),
            rng=rng,
            hit_pool=hit_pool,
            hot_target=hot_target,
            rewrite_keys=None,
        )
        for off in range(0, len(warmup_entries), c_size):
            finalize_and_persist_v4_chunk(
                compiled=compiled,
                extracted_entries=warmup_entries[off : off + c_size],
                m2_release=compiled_m2,
                store=store,
                persist_result=True,
                compact_trace=True,
                seed_declared_groups=False,
                max_chunk_size=c_size,
            )
        # Build 512 hot observations on `hot_target` so `hot_group` hits a genuinely hot group from tier 1 onward!
        for hc in range(16):
            h_ent = _build_fixed_s3_chunk_entries(
                compiled=compiled,
                m2_release=compiled_m2,
                workload="hot_group",
                tier_idx=99,
                chunk_idx=hc,
                chunk_size=c_size,
                rng=rng,
                hit_pool=hit_pool,
                hot_target=hot_target,
                rewrite_keys=None,
            )
            finalize_and_persist_v4_chunk(
                compiled=compiled,
                extracted_entries=h_ent,
                m2_release=compiled_m2,
                store=store,
                persist_result=True,
                compact_trace=True,
                seed_declared_groups=False,
                max_chunk_size=c_size,
            )

        tier_reports: list[dict[str, Any]] = []
        raw_chunk_samples: list[dict[str, Any]] = []

        with v4_gc_frozen_scope():
            for t_idx, target_g in enumerate(sorted_tiers):
                seed_info = seed_v4_scale_groups_db(
                    store,
                    profile_id=profile_id,
                    target_groups=target_g,
                    seed=int(seed) + t_idx,
                    release_id=compiled_m2.release_id,
                )
                groups_at_start = int(seed_info["groupsAfter"])

                # Prepare initial items for the `rewrite` workload (inserted before timing rewrite!)
                rw_key_chunks: list[list[str]] = []
                for c_idx in range(n_chunks):
                    init_entries = _build_fixed_s3_chunk_entries(
                        compiled=compiled,
                        m2_release=compiled_m2,
                        workload="new_keys",
                        tier_idx=100 + t_idx,
                        chunk_idx=c_idx,
                        chunk_size=c_size,
                        rng=rng,
                        hit_pool=hit_pool,
                        hot_target=hot_target,
                        rewrite_keys=None,
                    )
                    # Stamp deterministic dataset/recordId for rewrite targets
                    rkeys: list[str] = []
                    for i_e, ent in enumerate(init_entries):
                        rid = f"rw_t{t_idx}_c{c_idx:03d}_i{i_e:02d}"
                        ent["result"]["recordId"] = rid
                        ent["result"]["sourceDataset"] = "s3_rw"
                        rkeys.append(rid)
                    rw_key_chunks.append(rkeys)
                    finalize_and_persist_v4_chunk(
                        compiled=compiled,
                        extracted_entries=init_entries,
                        m2_release=compiled_m2,
                        store=store,
                        persist_result=True,
                        compact_trace=True,
                        seed_declared_groups=False,
                        max_chunk_size=c_size,
                    )

                workload_results: dict[str, Any] = {}
                tier_all_cpu: list[float] = []
                tier_all_wall: list[float] = []
                tier_over_budget = 0

                for wl in ("new_keys", "hits", "hot_group", "rewrite"):
                    wl_cpu: list[float] = []
                    wl_wall: list[float] = []
                    wl_grp_cpu: list[float] = []
                    wl_led_cpu: list[float] = []
                    wl_checkpoints = 0

                    for c_idx in range(n_chunks):
                        entries = _build_fixed_s3_chunk_entries(
                            compiled=compiled,
                            m2_release=compiled_m2,
                            workload=wl,
                            tier_idx=t_idx,
                            chunk_idx=c_idx,
                            chunk_size=c_size,
                            rng=rng,
                            hit_pool=hit_pool,
                            hot_target=hot_target,
                            rewrite_keys=rw_key_chunks[c_idx] if wl == "rewrite" else None,
                        )
                        checkpoint = None
                        if m3_checkpoints:
                            from product_intel.v4_checkpoint import prepare_block
                            from product_intel.v4_jobs import claim, extraction_config, freeze_manifest, scope_for

                            records = [dict(id=e["result"]["recordId"], fieldTexts=e["fieldTexts"],
                                            sourceRevision=e["sourceRevision"]) for e in entries]
                            scope = scope_for(profile_id, entries[0]["result"]["sourceDataset"])
                            config = extraction_config(compiled, models={}, request={}, images=False)
                            ticket = freeze_manifest(store, scope, records, config, bypass_cache=True)
                            run = claim(store, ticket, config)
                            checkpoint = prepare_block(store, run, records)
                            for pos, entry in zip(checkpoint.positions, entries, strict=True):
                                entry["inputDigest"] = pos.input_digest
                        _, st = finalize_and_persist_v4_chunk(
                            checkpoint=checkpoint,
                            compiled=compiled,
                            extracted_entries=entries,
                            m2_release=compiled_m2,
                            store=store,
                            persist_result=True,
                            compact_trace=True,
                            seed_declared_groups=False,
                            max_chunk_size=c_size,
                            defer_wal_checkpoint=True,
                        )
                        if m3_checkpoints:
                            assert st["cursor"]["processed"] == c_size and st["cursor"]["eof"]
                        cp_between = store.maybe_checkpoint_wal(mode="PASSIVE", advance_counter=False)
                        c_ms = float(st["groupingAndLedgerCpuMs"])
                        w_ms = float(st["groupingAndLedgerWallMs"])
                        wl_cpu.append(c_ms)
                        wl_wall.append(w_ms)
                        wl_grp_cpu.append(float(st["groupingCpuMs"]))
                        wl_led_cpu.append(float(st["ledgerCommitCpuMs"]))
                        if st.get("walCheckpoints"):
                            wl_checkpoints += len(st["walCheckpoints"])
                        if cp_between is not None:
                            wl_checkpoints += 1
                        if include_chunks:
                            raw_chunk_samples.append(
                                {
                                    "tierTargetGroups": target_g,
                                    "actualGroupsStart": groups_at_start,
                                    "workload": wl,
                                    "chunkIndex": c_idx,
                                    "chunkSize": c_size,
                                    "cpuMs": c_ms,
                                    "wallMs": w_ms,
                                    "groupingCpuMs": float(st["groupingCpuMs"]),
                                    "ledgerCommitCpuMs": float(st["ledgerCommitCpuMs"]),
                                    "hadWalCheckpoint": bool(st.get("walCheckpoints")),
                                    "hadBetweenChunkWalCheckpoint": cp_between is not None,
                                }
                            )

                    over_wl = sum(1 for x in wl_cpu if x > 200.0)
                    tier_over_budget += over_wl
                    tier_all_cpu.extend(wl_cpu)
                    tier_all_wall.extend(wl_wall)
                    workload_results[wl] = {
                        "chunks": n_chunks,
                        "chunkSize": c_size,
                        "cpuMs": _summarize_ms(wl_cpu),
                        "wallMs": _summarize_ms(wl_wall),
                        "groupingCpuMs": _summarize_ms(wl_grp_cpu),
                        "ledgerCommitCpuMs": _summarize_ms(wl_led_cpu),
                        "overBudgetChunks": over_wl,
                        "withinBudgetMaxCpu": max(wl_cpu) <= 200.0 if wl_cpu else True,
                        "periodicCheckpoints": wl_checkpoints,
                    }

                with closing(store._open_readonly_conn()) as rconn:
                    groups_end = int(
                        rconn.execute(
                            "SELECT COUNT(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged'",
                            (profile_id,),
                        ).fetchone()[0]
                    )
                    aliases_end = int(
                        rconn.execute(
                            "SELECT COUNT(*) FROM pi_attr_aliases WHERE profile_id = ?",
                            (profile_id,),
                        ).fetchone()[0]
                    )
                    obs_end = int(
                        rconn.execute(
                            "SELECT COUNT(*) FROM pi_item_observations WHERE profile_id = ?",
                            (profile_id,),
                        ).fetchone()[0]
                    )

                tier_reports.append(
                    {
                        "targetGroups": target_g,
                        "actualGroupsStart": groups_at_start,
                        "actualGroupsEnd": groups_end,
                        "actualAliases": aliases_end,
                        "actualObservations": obs_end,
                        "seedInfo": seed_info,
                        "workloads": workload_results,
                        "overallCpuMs": _summarize_ms(tier_all_cpu),
                        "overallWallMs": _summarize_ms(tier_all_wall),
                        "overBudgetChunks": tier_over_budget,
                        "withinBudgetMaxCpu": (max(tier_all_cpu) <= 200.0) if tier_all_cpu else True,
                    }
                )

        # Compute scaling slopes (ms per 10k groups) across tiers for each workload & overall
        xs_groups = [float(tr["actualGroupsStart"]) for tr in tier_reports]
        scaling_by_workload: dict[str, Any] = {}
        for wl in ("new_keys", "hits", "hot_group", "rewrite"):
            ys_p50 = [float(tr["workloads"][wl]["cpuMs"]["p50"]) for tr in tier_reports]
            ys_p95 = [float(tr["workloads"][wl]["cpuMs"]["p95"]) for tr in tier_reports]
            ys_max = [float(tr["workloads"][wl]["cpuMs"]["max"]) for tr in tier_reports]
            scaling_by_workload[wl] = {
                "slopeP50CpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_p50) * 10_000.0, 4),
                "slopeP95CpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_p95) * 10_000.0, 4),
                "slopeMaxCpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_max) * 10_000.0, 4),
                "ratioLastToFirstP50": round(ys_p50[-1] / max(0.001, ys_p50[0]), 3) if ys_p50 else 1.0,
            }

        ys_all_p50 = [float(tr["overallCpuMs"]["p50"]) for tr in tier_reports]
        ys_all_p95 = [float(tr["overallCpuMs"]["p95"]) for tr in tier_reports]
        ys_all_max = [float(tr["overallCpuMs"]["max"]) for tr in tier_reports]
        overall_scaling = {
            "slopeP50CpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_all_p50) * 10_000.0, 4),
            "slopeP95CpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_all_p95) * 10_000.0, 4),
            "slopeMaxCpuMsPer10kGroups": round(_ols_slope(xs_groups, ys_all_max) * 10_000.0, 4),
            "ratioLastToFirstP50": round(ys_all_p50[-1] / max(0.001, ys_all_p50[0]), 3) if ys_all_p50 else 1.0,
            "byWorkload": scaling_by_workload,
        }

        final_cp = store.close_v4_writer(checkpoint_truncate=True)
        s3_plans = collect_s3_explain_query_plans(store, profile_id)
        env_info = collect_runtime_environment(store)

        s5_report: dict[str, Any] | None = None
        if run_s5_at_final_tier:
            s5_report = await measure_s5_pagination_fastapi(
                store,
                profile_id,
                page_size=s5_page_size,
                trials=s5_trials,
            )

        total_over_budget = sum(int(tr["overBudgetChunks"]) for tr in tier_reports)
        max_cpu_all = max((float(tr["overallCpuMs"]["max"]) for tr in tier_reports), default=0.0)
        report: dict[str, Any] = {
            "meta": {
                "timestampUtc": utc_now_iso(),
                "benchmark": "v4_m3_s3_tiers" if m3_checkpoints else "v4_m2_s3_tiers",
                "profileId": profile_id,
                "profileDigests": compiled.digests,
                "m2ReleaseId": compiled_m2.release_id,
                "m2ReleaseDigest": compiled_m2.release_digest,
                "tiers": sorted_tiers,
                "chunksPerWorkload": n_chunks,
                "chunkSize": c_size,
                "seed": int(seed),
                "workDir": str(target_dir),
                "workDirRetained": bool(keep_work_dir or not auto_temp),
            },
            "environment": env_info,
            "finalWalCheckpoint": final_cp,
            "s3Tiers": tier_reports,
            "s3Scaling": overall_scaling,
            "s3Summary": {
                "budgetMs": 200.0,
                "totalMeasuredFullChunks": len(sorted_tiers) * 4 * n_chunks,
                "totalOverBudgetChunks": total_over_budget,
                "maxCpuMsAcrossAllTiers": round(max_cpu_all, 3),
                "allChunksWithin200msCpu": total_over_budget == 0,
            },
            "s3ExplainQueryPlans": s3_plans,
            **({"s5": s5_report} if s5_report is not None else {}),
        }
        if include_chunks:
            report["chunks"] = raw_chunk_samples
        return report
    finally:
        if store is not None:
            store.close()
        if auto_temp and not keep_work_dir:
            shutil.rmtree(target_dir, ignore_errors=True)
