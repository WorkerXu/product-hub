"""Independent SQLite store (`data/product_intel.db`) for the Product Attribute Center.

Tables:
- pi_settings
- pi_profiles
- pi_tree_nodes
- pi_attributes
- pi_attr_groups
- pi_attr_aliases
- pi_value_cache
- pi_discoveries
- pi_items
- pi_dataset_bindings
- pi_jobs
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import queue
import sqlite3
import threading
import time
from typing import Any, Callable
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.parsers import normalize_alias_key, slugify_code
from product_intel.schemas import DEFAULT_MODEL_SETTINGS


ChangeCallback = Callable[[str, str, str | None, dict[str, Any] | None], Any]
MAX_TREE_DEPTH = 12


class ProfileMaintenanceError(RuntimeError):
    """Raised when a V4 profile is paused for an in-place release or rollback maintenance window."""

    def __init__(self, profile_id: str, maintenance_job_id: str, message: str | None = None) -> None:
        self.profile_id = str(profile_id)
        self.maintenance_job_id = str(maintenance_job_id)
        super().__init__(
            message or f"Profile '{self.profile_id}' is in maintenance window (job={self.maintenance_job_id})."
        )


def strategy_to_legacy_grouping_mode(strategy: str | None) -> str:
    s = str(strategy or "").strip().lower()
    if s == "exact_code":
        return "exact_dict"
    if s == "raw_only":
        return "none"
    return "dict_then_llm_full"


def legacy_grouping_mode_to_strategy(mode: str | None, value_type: str = "text") -> str:
    m = str(mode or "").strip().lower()
    if m == "exact_dict":
        return "exact_code"
    if m == "none":
        return "raw_only"
    if m in ("dict_then_llm_full", "dict_then_recall_llm"):
        return "standard_guided"
    return "raw_only" if str(value_type or "").strip().lower() in ("numeric", "composite") else "standard_guided"


def _clean_str_list(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _mask_secret(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if len(val) <= 6:
        return "***"
    return f"{val[:3]}***{val[-4:]}"


_SQLITE_ASCII_LOWER_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def alias_differs_from_canon(raw_alias: str, normalized_alias: str, canonical_name: str) -> int:
    """Return 0 iff raw_alias and normalized_alias are both ASCII-case-equivalent to canonical_name (SQLite lower())."""
    c_low = str(canonical_name or "").translate(_SQLITE_ASCII_LOWER_TRANS)
    r_low = str(raw_alias or "").translate(_SQLITE_ASCII_LOWER_TRANS)
    return 0 if (r_low == c_low and str(normalized_alias or "") == c_low) else 1


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return deepcopy(default)
    try:
        return json.loads(raw)
    except Exception:
        return deepcopy(default)


class ProductIntelStore:
    """Thread-safe SQLite store (WAL mode) for Product Attribute Center state."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "product_intel.db"
        self._lock = threading.RLock()
        self._change_cb: ChangeCallback | None = None
        self._v4_writer_conn: sqlite3.Connection | None = None
        self._v4_ensured_totals_profiles: set[str] = set()
        self._v4_ensured_releases: set[tuple[str, str]] = set()
        self._v4_chunks_since_checkpoint: int = 0
        self._v4_wal_checkpoint_interval_chunks: int = 6
        self._v4_wal_checkpoint_bytes: int = 256 * 1024 * 1024
        self._v4_synchronous: str = "FULL"
        self._ro_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=8)
        self._v4_search_indexes_ready: bool = False
        self._init_schema()
        from product_intel.v5_store import V5CatalogStore
        self.v5 = V5CatalogStore(self)

    def _drain_ro_pool(self) -> None:
        pool = getattr(self, "_ro_pool", None)
        if pool is None:
            return
        while True:
            try:
                c = pool.get_nowait()
            except queue.Empty:
                break
            try:
                c.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self._drain_ro_pool()
            conn = getattr(self, "_v4_writer_conn", None)
            if conn is not None:
                self._v4_writer_conn = None
                conn.close()
        except Exception:
            pass

    def configure_v4_writer(
        self,
        *,
        synchronous: str | None = None,
        checkpoint_interval_chunks: int | None = None,
        wal_checkpoint_bytes: int | None = None,
    ) -> None:
        """Configure persistent V4 writer durability and explicit WAL checkpoint cadence."""
        with self._lock:
            if synchronous is not None:
                mode = str(synchronous).strip().upper()
                if mode not in ("NORMAL", "FULL", "EXTRA"):
                    raise ValueError(f"Unsupported WAL synchronous mode: {synchronous!r}")
                self._v4_synchronous = mode
                if self._v4_writer_conn is not None:
                    self._v4_writer_conn.execute(f"PRAGMA synchronous={mode}")
            if checkpoint_interval_chunks is not None:
                self._v4_wal_checkpoint_interval_chunks = max(0, int(checkpoint_interval_chunks))
            if wal_checkpoint_bytes is not None:
                self._v4_wal_checkpoint_bytes = max(0, int(wal_checkpoint_bytes))

    def get_v4_writer_conn(self) -> sqlite3.Connection:
        """Return (lazily opening) the reusable WAL write connection for V4 chunk commits.

        Caller MUST hold `self._lock`.
        """
        conn = self._v4_writer_conn
        if conn is not None:
            try:
                # Verify connection is still open without extra round-trips on normal path
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                return conn
            except sqlite3.ProgrammingError:
                self._v4_writer_conn = None
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA synchronous={self._v4_synchronous}")
        conn.execute("PRAGMA cache_size=-65536")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        self._v4_writer_conn = conn
        return conn

    def get_wal_size_bytes(self) -> int:
        wal_path = Path(f"{self.db_path}-wal")
        try:
            return int(wal_path.stat().st_size) if wal_path.is_file() else 0
        except OSError:
            return 0

    def get_sqlite_wal_config(self) -> dict[str, Any]:
        """Inspect active SQLite WAL, durability, and cache PRAGMAs on the V4 writer connection."""
        with self._lock:
            conn = self.get_v4_writer_conn()
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            sync_val = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            sync_names = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}
            auto_cp = int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
            cache_sz = int(conn.execute("PRAGMA cache_size").fetchone()[0])
            page_sz = int(conn.execute("PRAGMA page_size").fetchone()[0])
            temp_st = int(conn.execute("PRAGMA temp_store").fetchone()[0])
        return {
            "sqliteVersion": sqlite3.sqlite_version,
            "journalMode": jm,
            "synchronous": sync_names.get(sync_val, str(sync_val)),
            "synchronousLevel": sync_val,
            "walAutocheckpoint": auto_cp,
            "cacheSize": cache_sz,
            "pageSize": page_sz,
            "tempStore": temp_st,
            "checkpointIntervalChunks": self._v4_wal_checkpoint_interval_chunks,
            "walCheckpointBytes": self._v4_wal_checkpoint_bytes,
            "walSizeBytes": self.get_wal_size_bytes(),
        }

    def checkpoint_wal(self, mode: str = "PASSIVE") -> dict[str, Any]:
        """Execute an explicit SQLite WAL checkpoint and report exact CPU/wall/WAL-size deltas."""
        clean_mode = str(mode or "PASSIVE").strip().upper()
        if clean_mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
        with self._lock:
            if clean_mode in ("FULL", "RESTART", "TRUNCATE"):
                self._drain_ro_pool()
            wal_before = self.get_wal_size_bytes()
            t_wall0 = time.perf_counter()
            t_cpu0 = time.process_time()
            conn = self._v4_writer_conn
            opened_temp = False
            if conn is None:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=30.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.execute("PRAGMA busy_timeout=15000")
                opened_temp = True
            try:
                row = conn.execute(f"PRAGMA wal_checkpoint({clean_mode})").fetchone()
            finally:
                if opened_temp:
                    conn.close()
            wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 3)
            cpu_ms = round((time.process_time() - t_cpu0) * 1000.0, 3)
            wal_after = self.get_wal_size_bytes()
            self._v4_chunks_since_checkpoint = 0
            return {
                "mode": clean_mode,
                "busy": int(row[0]) if row is not None else 0,
                "logFrames": int(row[1]) if row is not None else 0,
                "checkpointedFrames": int(row[2]) if row is not None else 0,
                "walBytesBefore": wal_before,
                "walBytesAfter": wal_after,
                "cpuMs": cpu_ms,
                "wallMs": wall_ms,
            }

    def record_v4_chunk_committed(self) -> bool:
        """Advance the committed chunk counter without running a WAL checkpoint yet.

        Returns True when a periodic checkpoint is due (by chunk interval or WAL size).
        """
        with self._lock:
            self._v4_chunks_since_checkpoint += 1
            hit_interval = (
                self._v4_wal_checkpoint_interval_chunks > 0
                and self._v4_chunks_since_checkpoint >= self._v4_wal_checkpoint_interval_chunks
            )
            wal_bytes = self.get_wal_size_bytes() if self._v4_wal_checkpoint_bytes > 0 else 0
            hit_bytes = (
                self._v4_wal_checkpoint_bytes > 0
                and wal_bytes >= self._v4_wal_checkpoint_bytes
                and self._v4_chunks_since_checkpoint >= 6
            )
            return bool(hit_interval or hit_bytes)

    def maybe_checkpoint_wal(
        self,
        *,
        force: bool = False,
        mode: str = "PASSIVE",
        advance_counter: bool = True,
    ) -> dict[str, Any] | None:
        """Trigger an explicit bounded WAL checkpoint when cadence/size hits."""
        with self._lock:
            if advance_counter:
                self._v4_chunks_since_checkpoint += 1
            hit_interval = (
                self._v4_wal_checkpoint_interval_chunks > 0
                and self._v4_chunks_since_checkpoint >= self._v4_wal_checkpoint_interval_chunks
            )
            wal_bytes = self.get_wal_size_bytes() if self._v4_wal_checkpoint_bytes > 0 else 0
            hit_bytes = (
                self._v4_wal_checkpoint_bytes > 0
                and wal_bytes >= self._v4_wal_checkpoint_bytes
                and self._v4_chunks_since_checkpoint >= 6
            )
            if force:
                return self.checkpoint_wal(mode=mode)
            if hit_bytes:
                return self.checkpoint_wal(mode="TRUNCATE")
            if hit_interval:
                return self.checkpoint_wal(mode=mode)
            return None

    def close_v4_writer(self, *, checkpoint_truncate: bool = False) -> dict[str, Any] | None:
        """Close the cached V4 write connection, optionally running a final TRUNCATE checkpoint."""
        with self._lock:
            self._drain_ro_pool()
            cp_stats: dict[str, Any] | None = None
            if checkpoint_truncate:
                cp_stats = self.checkpoint_wal(mode="TRUNCATE")
            if self._v4_writer_conn is not None:
                try:
                    self._v4_writer_conn.close()
                finally:
                    self._v4_writer_conn = None
            self._v4_ensured_totals_profiles.clear()
            self._v4_ensured_releases.clear()
            self._v4_chunks_since_checkpoint = 0
            return cp_stats

    def close(self) -> None:
        self._drain_ro_pool()
        self.close_v4_writer(checkpoint_truncate=False)

    def _open_readonly_conn(self) -> sqlite3.Connection:
        uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA cache_size=-65536")
        conn.execute("PRAGMA mmap_size=4294967296")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @contextmanager
    def _borrow_readonly_conn(self):
        """Borrow a reusable read-only WAL connection from the pool to retain SQLite page cache."""
        if "_open_readonly_conn" in self.__dict__:
            # Preserve test monkeypatches on `store._open_readonly_conn`
            conn = self._open_readonly_conn()
            try:
                yield conn
            finally:
                conn.close()
            return
        conn: sqlite3.Connection | None = None
        while True:
            try:
                cand = self._ro_pool.get_nowait()
            except queue.Empty:
                break
            try:
                if cand.in_transaction:
                    cand.execute("ROLLBACK")
                conn = cand
                break
            except sqlite3.Error:
                try:
                    cand.close()
                except Exception:
                    pass
        if conn is None:
            conn = self._open_readonly_conn()
        healthy = True
        try:
            yield conn
        except Exception:
            healthy = False
            raise
        finally:
            if healthy:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    self._ro_pool.put_nowait(conn)
                    conn = None
                except (queue.Full, sqlite3.Error):
                    pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def set_change_callback(self, cb: ChangeCallback | None) -> None:
        self._change_cb = cb

    def _notify(self, action: str, entity_id: str | None = None, meta: dict[str, Any] | None = None) -> None:
        cb = self._change_cb
        if cb is not None:
            try:
                cb("product_intel", action, entity_id, meta or {})
            except Exception:
                pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pi_settings (
                    id TEXT PRIMARY KEY,
                    config_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pi_profiles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    parent_profile_id TEXT REFERENCES pi_profiles(id) ON DELETE SET NULL,
                    discover_undiscovered INTEGER NOT NULL DEFAULT 1,
                    ignored_discovery_keys_json TEXT NOT NULL DEFAULT '[]',
                    active_release_id TEXT,
                    maintenance_job_id TEXT,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pi_tree_nodes (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    parent_node_id TEXT REFERENCES pi_tree_nodes(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    route_attr_code TEXT NOT NULL DEFAULT '',
                    route_group_id TEXT REFERENCES pi_attr_groups(id) ON DELETE SET NULL,
                    disabled_attr_codes_json TEXT NOT NULL DEFAULT '[]',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, parent_node_id, route_attr_code, route_group_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_tree_nodes_profile_parent
                    ON pi_tree_nodes (profile_id, parent_node_id, sort_order);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_pi_tree_nodes_root
                    ON pi_tree_nodes (profile_id)
                    WHERE parent_node_id IS NULL;

                CREATE TABLE IF NOT EXISTS pi_attributes (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    node_id TEXT REFERENCES pi_tree_nodes(id) ON DELETE CASCADE,
                    code TEXT NOT NULL,
                    label TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    extraction_hint TEXT NOT NULL DEFAULT '',
                    required INTEGER NOT NULL DEFAULT 0,
                    multi_value INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    value_type TEXT NOT NULL DEFAULT 'text',
                    parse_config_json TEXT NOT NULL DEFAULT '{}',
                    image_policy TEXT NOT NULL DEFAULT 'never',
                    image_config_json TEXT NOT NULL DEFAULT '{}',
                    grouping_mode TEXT NOT NULL DEFAULT 'none',
                    grouping_config_json TEXT NOT NULL DEFAULT '{}',
                    extraction_strategy TEXT NOT NULL DEFAULT 'standard_guided',
                    max_groups_per_call INTEGER NOT NULL DEFAULT 40,
                    auto_alias_enabled INTEGER NOT NULL DEFAULT 1,
                    auto_alias_max_len INTEGER NOT NULL DEFAULT 20,
                    scope_attr_codes_json TEXT NOT NULL DEFAULT '[]',
                    source_field_hints_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, node_id, code)
                );

                CREATE TABLE IF NOT EXISTS pi_attr_groups (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    group_code TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    merged_into_group_id TEXT REFERENCES pi_attr_groups(id) ON DELETE SET NULL,
                    embedding_json TEXT,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    natural_key_json TEXT,
                    value_type TEXT,
                    target_concept_id TEXT,
                    declared_in_release_id TEXT,
                    has_extra_alias INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, attr_code, scope_key, group_code)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_groups_lookup
                    ON pi_attr_groups (profile_id, attr_code, scope_key, status);

                CREATE TABLE IF NOT EXISTS pi_attr_aliases (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL REFERENCES pi_attr_groups(id) ON DELETE CASCADE,
                    raw_alias TEXT NOT NULL,
                    normalized_alias TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'manual',
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    last_hit_at TEXT,
                    rule_id TEXT,
                    rule_kind TEXT,
                    declared_in_release_id TEXT,
                    differs_from_canon INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    UNIQUE (profile_id, attr_code, scope_key, normalized_alias)
                );

                CREATE TABLE IF NOT EXISTS pi_value_cache (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    normalized_value TEXT NOT NULL,
                    group_id TEXT NOT NULL REFERENCES pi_attr_groups(id) ON DELETE CASCADE,
                    source_path TEXT NOT NULL DEFAULT 'llm_full',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, attr_code, scope_key, normalized_value)
                );

                CREATE TABLE IF NOT EXISTS pi_discoveries (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    suggested_code TEXT NOT NULL,
                    suggested_label TEXT NOT NULL,
                    occurrence_count INTEGER NOT NULL DEFAULT 1,
                    sample_values_json TEXT NOT NULL DEFAULT '[]',
                    sample_evidences_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'open',
                    adopted_attr_code TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    UNIQUE (profile_id, suggested_code)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_discoveries_profile_status
                    ON pi_discoveries (profile_id, status, occurrence_count DESC);

                CREATE TABLE IF NOT EXISTS pi_items (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    profile_version INTEGER NOT NULL DEFAULT 1,
                    item_key TEXT,
                    source_dataset TEXT,
                    source_record_id TEXT,
                    source_revision TEXT,
                    input_text TEXT NOT NULL DEFAULT '',
                    input_images_json TEXT NOT NULL DEFAULT '[]',
                    bound_fields_json TEXT NOT NULL DEFAULT '{}',
                    oov_evidences_json TEXT NOT NULL DEFAULT '[]',
                    routed_category TEXT,
                    canonical_brand TEXT,
                    attributes_json TEXT NOT NULL DEFAULT '{}',
                    groups_json TEXT NOT NULL DEFAULT '{}',
                    discovered_attributes_json TEXT NOT NULL DEFAULT '[]',
                    matched_node_path_json TEXT NOT NULL DEFAULT '[]',
                    trace_json TEXT NOT NULL DEFAULT '{}',
                    content_hash TEXT NOT NULL DEFAULT '',
                    image_triggered INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'completed',
                    error_message TEXT,
                    last_success_release_id TEXT,
                    last_attempt_status TEXT,
                    last_attempt_error TEXT,
                    last_attempt_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pi_items_hash
                    ON pi_items (profile_id, profile_version, content_hash);
                CREATE INDEX IF NOT EXISTS idx_pi_items_source
                    ON pi_items (source_dataset, source_record_id);

                CREATE TABLE IF NOT EXISTS pi_dataset_bindings (
                    id TEXT PRIMARY KEY,
                    dataset_name TEXT NOT NULL,
                    rule_id TEXT,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    text_fields_json TEXT NOT NULL DEFAULT '[]',
                    image_fields_json TEXT NOT NULL DEFAULT '[]',
                    auto_trigger INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pi_bindings_dataset
                    ON pi_dataset_bindings (dataset_name, enabled, auto_trigger);

                CREATE TABLE IF NOT EXISTS pi_jobs (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    dataset_name TEXT NOT NULL,
                    rule_id TEXT,
                    binding_id TEXT,
                    trigger_source TEXT NOT NULL DEFAULT 'manual',
                    status TEXT NOT NULL DEFAULT 'queued',
                    total INTEGER NOT NULL DEFAULT 0,
                    processed INTEGER NOT NULL DEFAULT 0,
                    succeeded INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    cache_hit_count INTEGER NOT NULL DEFAULT 0,
                    image_triggered_count INTEGER NOT NULL DEFAULT 0,
                    dict_hit_count INTEGER NOT NULL DEFAULT 0,
                    llm_group_calls INTEGER NOT NULL DEFAULT 0,
                    new_groups_created INTEGER NOT NULL DEFAULT 0,
                    discoveries_found INTEGER NOT NULL DEFAULT 0,
                    resume_cursor_json TEXT,
                    job_params_json TEXT,
                    resumed_from TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pi_semantic_edges (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    domain_key TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    left_key TEXT NOT NULL,
                    right_key TEXT NOT NULL,
                    policy_hash TEXT NOT NULL DEFAULT '',
                    relation TEXT NOT NULL,
                    broader_key TEXT NOT NULL DEFAULT '',
                    witness_text TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, domain_key, scope_key, left_key, right_key, policy_hash)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_sem_edges_scope
                    ON pi_semantic_edges (profile_id, domain_key, scope_key, policy_hash);

                CREATE TABLE IF NOT EXISTS pi_concept_cards (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    domain_key TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    surface_key TEXT NOT NULL,
                    policy_hash TEXT NOT NULL DEFAULT '',
                    card_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, domain_key, scope_key, surface_key, policy_hash)
                );

                CREATE TABLE IF NOT EXISTS pi_taxonomy_edges (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    child_group_id TEXT NOT NULL REFERENCES pi_attr_groups(id) ON DELETE CASCADE,
                    parent_group_id TEXT NOT NULL REFERENCES pi_attr_groups(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, attr_code, scope_key, child_group_id, parent_group_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_tax_child
                    ON pi_taxonomy_edges (child_group_id);
                CREATE INDEX IF NOT EXISTS idx_pi_tax_parent
                    ON pi_taxonomy_edges (parent_group_id);

                CREATE TABLE IF NOT EXISTS pi_item_observations (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    item_key TEXT NOT NULL,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    alias_id TEXT NOT NULL REFERENCES pi_attr_aliases(id) ON DELETE CASCADE,
                    source TEXT NOT NULL DEFAULT 'text',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, item_key, attr_code, scope_key, alias_id)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS idx_pi_obs_alias
                    ON pi_item_observations (alias_id);

                CREATE TABLE IF NOT EXISTS pi_v4_release (
                    release_id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    parent_release_id TEXT REFERENCES pi_v4_release(release_id) ON DELETE SET NULL,
                    release_digest TEXT NOT NULL,
                    key_encoding_version TEXT NOT NULL DEFAULT 'v4_m2_key.v1',
                    lexicon_version TEXT NOT NULL,
                    lexicon_manifest_sha256 TEXT NOT NULL,
                    equivalence_table_sha256 TEXT NOT NULL,
                    approved_batch_id TEXT,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v4_release_profile
                    ON pi_v4_release (profile_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS pi_v4_group_totals (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    attr_code TEXT NOT NULL,
                    status TEXT NOT NULL,
                    group_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, attr_code, status)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS pi_v4_review_candidate (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    batch_id TEXT NOT NULL,
                    attr_code TEXT NOT NULL,
                    brand_scope TEXT NOT NULL DEFAULT '',
                    normalized_surface TEXT NOT NULL,
                    raw_surface TEXT NOT NULL,
                    candidate_kind TEXT NOT NULL DEFAULT 'oov',
                    distinct_item_count INTEGER NOT NULL DEFAULT 0,
                    representative_samples_json TEXT NOT NULL DEFAULT '[]',
                    suggested_action TEXT,
                    suggested_target_concept_id TEXT,
                    suggested_target_name TEXT,
                    suggested_rule_kind TEXT NOT NULL DEFAULT 'nickname',
                    vote_9b_json TEXT,
                    vote_4b_json TEXT,
                    vote_status TEXT NOT NULL DEFAULT 'pending',
                    vote_detail_json TEXT NOT NULL DEFAULT '{}',
                    review_status TEXT NOT NULL DEFAULT 'pending',
                    target_concept_id TEXT,
                    target_canonical_name TEXT,
                    rule_kind TEXT,
                    applicable_categories_json TEXT NOT NULL DEFAULT '[]',
                    allowed_fields_json TEXT NOT NULL DEFAULT '[]',
                    decision_operator TEXT,
                    decision_reason TEXT,
                    decision_idempotency_key TEXT,
                    decision_base_release_id TEXT,
                    decided_at TEXT,
                    decided_release_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (batch_id, attr_code, brand_scope, normalized_surface)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_query
                    ON pi_v4_review_candidate (profile_id, review_status, distinct_item_count DESC, id ASC);
                CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_batch
                    ON pi_v4_review_candidate (batch_id, attr_code, brand_scope);
                CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_vote
                    ON pi_v4_review_candidate (profile_id, vote_status, review_status, distinct_item_count DESC, id ASC);
                """
            )
            self._migrate_schema_conn(conn)

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r["name"]) for r in rows}

    def _ensure_root_node_conn(self, conn: sqlite3.Connection, profile_id: str, now: str | None = None) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id IS NULL LIMIT 1",
            (profile_id,),
        ).fetchone()
        if row is not None:
            return row
        ts = now or utc_now_iso()
        nid = f"node_{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO pi_tree_nodes (
                id, profile_id, parent_node_id, name, route_attr_code, route_group_id,
                disabled_attr_codes_json, sort_order, enabled, created_at, updated_at
            ) VALUES (?, ?, NULL, '根层', '', NULL, '[]', 0, 1, ?, ?)
            """,
            (nid, profile_id, ts, ts),
        )
        created = conn.execute("SELECT * FROM pi_tree_nodes WHERE id = ?", (nid,)).fetchone()
        assert created is not None
        return created

    def _migrate_schema_conn(self, conn: sqlite3.Connection) -> None:
        # Concurrent resume processes can open the same ledger. Serialize the schema
        # checks and DROP/CREATE trigger pairs along with the legacy queue backfill.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        now = utc_now_iso()

        # 1. pi_attr_aliases: hit_count & last_hit_at
        alias_cols = self._table_columns(conn, "pi_attr_aliases")
        if "hit_count" not in alias_cols:
            conn.execute("ALTER TABLE pi_attr_aliases ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 1")
        if "last_hit_at" not in alias_cols:
            conn.execute("ALTER TABLE pi_attr_aliases ADD COLUMN last_hit_at TEXT")

        # 2. pi_items: matched_node_path_json
        item_cols = self._table_columns(conn, "pi_items")
        if "matched_node_path_json" not in item_cols:
            conn.execute("ALTER TABLE pi_items ADD COLUMN matched_node_path_json TEXT NOT NULL DEFAULT '[]'")

        # 2b. pi_jobs: skipped_count, resume_cursor_json, job_params_json, resumed_from, cancel_requested
        job_cols = self._table_columns(conn, "pi_jobs")
        if "skipped_count" not in job_cols:
            conn.execute("ALTER TABLE pi_jobs ADD COLUMN skipped_count INTEGER NOT NULL DEFAULT 0")
        if "resume_cursor_json" not in job_cols:
            conn.execute("ALTER TABLE pi_jobs ADD COLUMN resume_cursor_json TEXT")
        if "job_params_json" not in job_cols:
            conn.execute("ALTER TABLE pi_jobs ADD COLUMN job_params_json TEXT")
        if "resumed_from" not in job_cols:
            conn.execute("ALTER TABLE pi_jobs ADD COLUMN resumed_from TEXT")
        if "cancel_requested" not in job_cols:
            conn.execute("ALTER TABLE pi_jobs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")

        # 3. Ensure every existing profile has a root node in pi_tree_nodes
        root_by_profile: dict[str, str] = {}
        prof_rows = conn.execute("SELECT id FROM pi_profiles").fetchall()
        for prow in prof_rows:
            pid = str(prow["id"])
            root_row = self._ensure_root_node_conn(conn, pid, now=now)
            root_by_profile[pid] = str(root_row["id"])

        # 4. pi_attributes: v2 columns + UNIQUE(profile_id, node_id, code) rebuild migration
        attr_cols = self._table_columns(conn, "pi_attributes")
        required_v2_cols = {
            "node_id",
            "extraction_strategy",
            "max_groups_per_call",
            "auto_alias_enabled",
            "auto_alias_max_len",
            "scope_attr_codes_json",
            "source_field_hints_json",
        }
        sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pi_attributes'"
        ).fetchone()
        table_sql = str(sql_row["sql"] if sql_row else "")
        compact_sql = "".join(table_sql.lower().split())
        has_v2_unique = "unique(profile_id,node_id,code)" in compact_sql

        if not required_v2_cols.issubset(attr_cols) or not has_v2_unique:
            existing_rows = conn.execute("SELECT * FROM pi_attributes").fetchall()
            valid_node_ids = {
                str(r["id"]) for r in conn.execute("SELECT id FROM pi_tree_nodes").fetchall()
            }
            conn.execute("DROP TABLE IF EXISTS pi_attributes_v2")
            conn.execute(
                """
                CREATE TABLE pi_attributes_v2 (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    node_id TEXT REFERENCES pi_tree_nodes(id) ON DELETE CASCADE,
                    code TEXT NOT NULL,
                    label TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    extraction_hint TEXT NOT NULL DEFAULT '',
                    required INTEGER NOT NULL DEFAULT 0,
                    multi_value INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    value_type TEXT NOT NULL DEFAULT 'text',
                    parse_config_json TEXT NOT NULL DEFAULT '{}',
                    image_policy TEXT NOT NULL DEFAULT 'never',
                    image_config_json TEXT NOT NULL DEFAULT '{}',
                    grouping_mode TEXT NOT NULL DEFAULT 'none',
                    grouping_config_json TEXT NOT NULL DEFAULT '{}',
                    extraction_strategy TEXT NOT NULL DEFAULT 'standard_guided',
                    max_groups_per_call INTEGER NOT NULL DEFAULT 40,
                    auto_alias_enabled INTEGER NOT NULL DEFAULT 1,
                    auto_alias_max_len INTEGER NOT NULL DEFAULT 20,
                    scope_attr_codes_json TEXT NOT NULL DEFAULT '[]',
                    source_field_hints_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, node_id, code)
                )
                """
            )
            for row in existing_rows:
                rd = dict(row)
                pid = str(rd["profile_id"])
                nid = rd.get("node_id")
                if not nid or str(nid) not in valid_node_ids:
                    nid = root_by_profile.get(pid)
                    if not nid:
                        nid = str(self._ensure_root_node_conn(conn, pid, now=now)["id"])
                        root_by_profile[pid] = nid

                gcfg = _json_loads(rd.get("grouping_config_json"), {})
                raw_strategy = str(rd.get("extraction_strategy") or "").strip()
                if raw_strategy not in ("standard_guided", "exact_code", "raw_only"):
                    raw_strategy = legacy_grouping_mode_to_strategy(
                        rd.get("grouping_mode"),
                        str(rd.get("value_type") or "text"),
                    )

                raw_scopes = _json_loads(rd.get("scope_attr_codes_json"), None)
                if isinstance(raw_scopes, list) and raw_scopes:
                    scope_codes = _clean_str_list(raw_scopes)
                else:
                    legacy_scope = str(gcfg.get("scopeAttrCode") or "").strip()
                    scope_codes = [legacy_scope] if legacy_scope else []

                raw_hints = _json_loads(rd.get("source_field_hints_json"), [])
                source_hints = _clean_str_list(raw_hints)

                max_groups = int(rd.get("max_groups_per_call") or 40)
                max_groups = max(5, min(200, max_groups))
                auto_alias_enabled = int(bool(rd["auto_alias_enabled"])) if "auto_alias_enabled" in rd and rd["auto_alias_enabled"] is not None else 1
                auto_alias_max_len = int(rd.get("auto_alias_max_len") or 20)
                auto_alias_max_len = max(1, min(200, auto_alias_max_len))

                conn.execute(
                    """
                    INSERT INTO pi_attributes_v2 (
                        id, profile_id, node_id, code, label, description, extraction_hint,
                        required, multi_value, enabled, sort_order,
                        value_type, parse_config_json, image_policy, image_config_json,
                        grouping_mode, grouping_config_json,
                        extraction_strategy, max_groups_per_call, auto_alias_enabled,
                        auto_alias_max_len, scope_attr_codes_json, source_field_hints_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rd["id"],
                        pid,
                        nid,
                        rd["code"],
                        rd["label"],
                        rd.get("description", ""),
                        rd.get("extraction_hint", ""),
                        int(rd.get("required", 0)),
                        int(rd.get("multi_value", 0)),
                        int(rd.get("enabled", 1)),
                        int(rd.get("sort_order", 0)),
                        rd.get("value_type", "text"),
                        rd.get("parse_config_json", "{}"),
                        rd.get("image_policy", "never"),
                        rd.get("image_config_json", "{}"),
                        rd.get("grouping_mode", "none"),
                        rd.get("grouping_config_json", "{}"),
                        raw_strategy,
                        max_groups,
                        auto_alias_enabled,
                        auto_alias_max_len,
                        _json_dumps(scope_codes),
                        _json_dumps(source_hints),
                        rd["created_at"],
                        rd["updated_at"],
                    ),
                )
            conn.execute("DROP TABLE pi_attributes")
            conn.execute("ALTER TABLE pi_attributes_v2 RENAME TO pi_attributes")
        else:
            # Idempotent backfill for any attribute rows missing node_id
            null_rows = conn.execute("SELECT id, profile_id FROM pi_attributes WHERE node_id IS NULL").fetchall()
            for r in null_rows:
                pid = str(r["profile_id"])
                nid = root_by_profile.get(pid) or str(self._ensure_root_node_conn(conn, pid, now=now)["id"])
                conn.execute("UPDATE pi_attributes SET node_id = ? WHERE id = ?", (nid, r["id"]))

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pi_attributes_node ON pi_attributes (profile_id, node_id, sort_order)"
        )

        # 5. V4 M2 Phase A schema extensions (idempotent ALTER TABLE + WITHOUT ROWID migration + indexes)
        prof_cols = self._table_columns(conn, "pi_profiles")
        if "active_release_id" not in prof_cols:
            conn.execute("ALTER TABLE pi_profiles ADD COLUMN active_release_id TEXT")
        if "maintenance_job_id" not in prof_cols:
            conn.execute("ALTER TABLE pi_profiles ADD COLUMN maintenance_job_id TEXT")

        item_cols = self._table_columns(conn, "pi_items")
        for col_name, col_ddl in (
            ("item_key", "TEXT"),
            ("source_revision", "TEXT"),
            ("bound_fields_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("oov_evidences_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("routed_category", "TEXT"),
            ("canonical_brand", "TEXT"),
            ("last_success_release_id", "TEXT"),
            ("last_attempt_status", "TEXT"),
            ("last_attempt_error", "TEXT"),
            ("last_attempt_at", "TEXT"),
            ("review_status", "TEXT NOT NULL DEFAULT ''"),
            ("review_priority", "TEXT NOT NULL DEFAULT ''"),
            ("evidence_grade", "TEXT NOT NULL DEFAULT ''"),
            ("pipeline_version", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in item_cols:
                conn.execute(f"ALTER TABLE pi_items ADD COLUMN {col_name} {col_ddl}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_model_search_cache (
                cache_key TEXT PRIMARY KEY,
                norm_brand TEXT NOT NULL DEFAULT '',
                norm_model TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                evidence_grade TEXT NOT NULL DEFAULT 'D',
                verification_note TEXT NOT NULL DEFAULT '',
                attributes_json TEXT NOT NULL DEFAULT '{}',
                sources_json TEXT NOT NULL DEFAULT '[]',
                ref_images_json TEXT NOT NULL DEFAULT '[]',
                tool_result_count INTEGER NOT NULL DEFAULT 0,
                pipeline_version TEXT NOT NULL DEFAULT 'v3_hybrid',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        grp_cols = self._table_columns(conn, "pi_attr_groups")
        for col_name, col_ddl in (
            ("hit_count", "INTEGER NOT NULL DEFAULT 0"),
            ("natural_key_json", "TEXT"),
            ("value_type", "TEXT"),
            ("target_concept_id", "TEXT"),
            ("declared_in_release_id", "TEXT"),
        ):
            if col_name not in grp_cols:
                conn.execute(f"ALTER TABLE pi_attr_groups ADD COLUMN {col_name} {col_ddl}")
        need_backfill_has_extra = "has_extra_alias" not in grp_cols
        if need_backfill_has_extra:
            conn.execute("ALTER TABLE pi_attr_groups ADD COLUMN has_extra_alias INTEGER NOT NULL DEFAULT 1")

        alias_cols = self._table_columns(conn, "pi_attr_aliases")
        for col_name, col_ddl in (
            ("rule_id", "TEXT"),
            ("rule_kind", "TEXT"),
            ("declared_in_release_id", "TEXT"),
        ):
            if col_name not in alias_cols:
                conn.execute(f"ALTER TABLE pi_attr_aliases ADD COLUMN {col_name} {col_ddl}")
        if "differs_from_canon" not in alias_cols:
            conn.execute("ALTER TABLE pi_attr_aliases ADD COLUMN differs_from_canon INTEGER NOT NULL DEFAULT 1")
            conn.execute(
                """
                UPDATE pi_attr_aliases
                SET differs_from_canon = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM pi_attr_groups g
                        WHERE g.id = pi_attr_aliases.group_id
                          AND lower(pi_attr_aliases.raw_alias) = lower(g.canonical_name)
                          AND pi_attr_aliases.normalized_alias = lower(g.canonical_name)
                    ) THEN 0 ELSE 1 END
                """
            )
            need_backfill_has_extra = True
        if need_backfill_has_extra:
            conn.execute(
                """
                UPDATE pi_attr_groups
                SET has_extra_alias = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM pi_attr_aliases a
                        WHERE a.group_id = pi_attr_groups.id AND a.differs_from_canon = 1
                    ) THEN 1 ELSE 0 END
                """
            )

        # 5b. Migrate pi_item_observations to WITHOUT ROWID (verifying row count & FK integrity) and drop idx_pi_obs_scope
        obs_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'pi_item_observations'"
        ).fetchone()
        obs_table_sql = str(obs_sql_row["sql"] if obs_sql_row else "")
        if obs_table_sql and "without rowid" not in obs_table_sql.lower():
            old_obs_count = int(conn.execute("SELECT COUNT(*) AS cnt FROM pi_item_observations").fetchone()["cnt"])
            conn.execute("DROP TABLE IF EXISTS pi_item_observations_v4_new")
            conn.execute(
                """
                CREATE TABLE pi_item_observations_v4_new (
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                    item_key TEXT NOT NULL,
                    attr_code TEXT NOT NULL,
                    scope_key TEXT NOT NULL DEFAULT '',
                    alias_id TEXT NOT NULL REFERENCES pi_attr_aliases(id) ON DELETE CASCADE,
                    source TEXT NOT NULL DEFAULT 'text',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, item_key, attr_code, scope_key, alias_id)
                ) WITHOUT ROWID
                """
            )
            conn.execute(
                """
                INSERT INTO pi_item_observations_v4_new (
                    profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                )
                SELECT profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                FROM pi_item_observations
                """
            )
            new_obs_count = int(
                conn.execute("SELECT COUNT(*) AS cnt FROM pi_item_observations_v4_new").fetchone()["cnt"]
            )
            if new_obs_count != old_obs_count:
                raise RuntimeError(
                    f"pi_item_observations WITHOUT ROWID migration row count mismatch: "
                    f"old={old_obs_count} vs new={new_obs_count}"
                )
            fk_issues = conn.execute("PRAGMA foreign_key_check(pi_item_observations_v4_new)").fetchall()
            if fk_issues:
                raise RuntimeError(
                    f"pi_item_observations WITHOUT ROWID migration FK check failed: {len(fk_issues)} violation(s)"
                )
            conn.execute("DROP TABLE pi_item_observations")
            conn.execute("ALTER TABLE pi_item_observations_v4_new RENAME TO pi_item_observations")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pi_obs_alias ON pi_item_observations (alias_id)")

        conn.execute("DROP INDEX IF EXISTS idx_pi_obs_scope")

        # 5c. V4 M2 indexes (pi_items unique/filter, pi_jobs maintenance check, pagination, alias order)
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_pi_items_profile_item_key
                ON pi_items (profile_id, item_key)
                WHERE item_key IS NOT NULL AND item_key != ''
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_items_profile_cat_brand
                ON pi_items (profile_id, routed_category, canonical_brand)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_items_profile_updated
                ON pi_items (profile_id, updated_at DESC, id DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_items_profile_visual_updated
                ON pi_items (profile_id, image_triggered, updated_at DESC, id DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_items_profile_review
                ON pi_items (profile_id, review_status, updated_at DESC, id DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_jobs_profile_status
                ON pi_jobs (profile_id, status)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_page
                ON pi_attr_groups (profile_id, attr_code, scope_key, group_code, id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_page_active
                ON pi_attr_groups (profile_id, attr_code, scope_key, group_code, id)
                WHERE status = 'active'
            """
        )
        pnm_cols = [str(r["name"]) for r in conn.execute("PRAGMA index_info(idx_pi_groups_page_not_merged)").fetchall()]
        if pnm_cols != ["profile_id", "attr_code", "scope_key", "group_code", "id", "status", "canonical_name", "has_extra_alias"]:
            conn.execute("DROP INDEX IF EXISTS idx_pi_groups_page_not_merged")
            conn.execute(
                """
                CREATE INDEX idx_pi_groups_page_not_merged
                    ON pi_attr_groups (profile_id, attr_code, scope_key, group_code, id, status, canonical_name, has_extra_alias)
                    WHERE status != 'merged'
                """
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_page_pending
                ON pi_attr_groups (profile_id, attr_code, scope_key, group_code, id)
                WHERE status = 'pending'
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_page_merged
                ON pi_attr_groups (profile_id, attr_code, scope_key, group_code, id)
                WHERE status = 'merged'
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_scope_page_not_merged
                ON pi_attr_groups (profile_id, scope_key, attr_code, group_code, id, status)
                WHERE status != 'merged'
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_merged_into
                ON pi_attr_groups (merged_into_group_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_tree_nodes_route_group
                ON pi_tree_nodes (route_group_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_value_cache_group
                ON pi_value_cache (group_id)
            """
        )
        conn.execute("DROP INDEX IF EXISTS idx_pi_groups_search_text")
        sc_cols = [str(r["name"]) for r in conn.execute("PRAGMA index_info(idx_pi_groups_search_canon)").fetchall()]
        if sc_cols != ["profile_id", "attr_code", "canonical_name", "id", "status", "has_extra_alias"]:
            conn.execute("DROP INDEX IF EXISTS idx_pi_groups_search_canon")
            conn.execute(
                """
                CREATE INDEX idx_pi_groups_search_canon
                    ON pi_attr_groups (profile_id, attr_code, canonical_name, id, status, has_extra_alias)
                    WHERE status != 'merged'
                """
            )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_groups_nonhex_code
                ON pi_attr_groups (profile_id, attr_code, group_code, id, status)
                WHERE status != 'merged' AND (length(group_code) != 64 OR group_code GLOB '*[^0-9a-f]*')
            """
        )
        conn.execute("DROP INDEX IF EXISTS idx_pi_aliases_group")
        conn.execute("DROP INDEX IF EXISTS idx_pi_aliases_group_raw")
        conn.execute("DROP INDEX IF EXISTS idx_pi_aliases_search_text")
        conn.execute("DROP INDEX IF EXISTS idx_pi_aliases_search_raw")
        conn.execute("DROP INDEX IF EXISTS idx_pi_aliases_search_norm_diff")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_aliases_group_order
                ON pi_attr_aliases (group_id, hit_count DESC, created_at ASC, id ASC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_aliases_extra_search
                ON pi_attr_aliases (profile_id, attr_code, raw_alias, normalized_alias, group_id)
                WHERE differs_from_canon = 1
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_aliases_group_extra
                ON pi_attr_aliases (group_id, raw_alias, normalized_alias)
                WHERE differs_from_canon = 1
            """
        )
        conn.execute("DROP TRIGGER IF EXISTS trg_pi_groups_canon_upd")
        conn.execute(
            """
            CREATE TRIGGER trg_pi_groups_canon_upd
            AFTER UPDATE OF canonical_name ON pi_attr_groups
            WHEN NEW.canonical_name != OLD.canonical_name
            BEGIN
                UPDATE pi_attr_aliases
                SET differs_from_canon = CASE
                    WHEN lower(raw_alias) = lower(NEW.canonical_name)
                     AND normalized_alias = lower(NEW.canonical_name)
                    THEN 0 ELSE 1 END
                WHERE group_id = NEW.id;
                UPDATE pi_attr_groups
                SET has_extra_alias = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM pi_attr_aliases a
                        WHERE a.group_id = NEW.id AND a.differs_from_canon = 1
                    ) THEN 1 ELSE 0 END
                WHERE id = NEW.id;
            END
            """
        )
        conn.execute("DROP TRIGGER IF EXISTS trg_pi_aliases_extra_ins")
        conn.execute(
            """
            CREATE TRIGGER trg_pi_aliases_extra_ins
            AFTER INSERT ON pi_attr_aliases
            WHEN NEW.differs_from_canon = 1
            BEGIN
                UPDATE pi_attr_groups
                SET has_extra_alias = 1
                WHERE id = NEW.group_id AND has_extra_alias = 0;
            END
            """
        )
        conn.execute("DROP TRIGGER IF EXISTS trg_pi_aliases_diff_upd")
        conn.execute(
            """
            CREATE TRIGGER trg_pi_aliases_diff_upd
            AFTER UPDATE OF group_id, raw_alias, normalized_alias ON pi_attr_aliases
            WHEN NEW.group_id != OLD.group_id
              OR NEW.raw_alias != OLD.raw_alias
              OR NEW.normalized_alias != OLD.normalized_alias
            BEGIN
                UPDATE pi_attr_aliases
                SET differs_from_canon = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM pi_attr_groups g
                        WHERE g.id = NEW.group_id
                          AND lower(NEW.raw_alias) = lower(g.canonical_name)
                          AND NEW.normalized_alias = lower(g.canonical_name)
                    ) THEN 0 ELSE 1 END
                WHERE id = NEW.id;
                UPDATE pi_attr_groups
                SET has_extra_alias = 1
                WHERE id = NEW.group_id AND has_extra_alias = 0
                  AND EXISTS (SELECT 1 FROM pi_attr_aliases WHERE id = NEW.id AND differs_from_canon = 1);
            END
            """
        )
        self._v4_search_indexes_ready = True
        # 5d. V4 M2 Phase C review candidate table & indexes (idempotent for older DBs)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pi_v4_review_candidate (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
                batch_id TEXT NOT NULL,
                attr_code TEXT NOT NULL,
                brand_scope TEXT NOT NULL DEFAULT '',
                normalized_surface TEXT NOT NULL,
                raw_surface TEXT NOT NULL,
                candidate_kind TEXT NOT NULL DEFAULT 'oov',
                distinct_item_count INTEGER NOT NULL DEFAULT 0,
                representative_samples_json TEXT NOT NULL DEFAULT '[]',
                suggested_action TEXT,
                suggested_target_concept_id TEXT,
                suggested_target_name TEXT,
                suggested_rule_kind TEXT NOT NULL DEFAULT 'nickname',
                vote_9b_json TEXT,
                vote_4b_json TEXT,
                vote_status TEXT NOT NULL DEFAULT 'pending',
                vote_detail_json TEXT NOT NULL DEFAULT '{}',
                review_status TEXT NOT NULL DEFAULT 'pending',
                target_concept_id TEXT,
                target_canonical_name TEXT,
                rule_kind TEXT,
                applicable_categories_json TEXT NOT NULL DEFAULT '[]',
                allowed_fields_json TEXT NOT NULL DEFAULT '[]',
                decision_operator TEXT,
                decision_reason TEXT,
                decision_idempotency_key TEXT,
                decision_base_release_id TEXT,
                decided_at TEXT,
                decided_release_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (batch_id, attr_code, brand_scope, normalized_surface)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_query
                ON pi_v4_review_candidate (profile_id, review_status, distinct_item_count DESC, id ASC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_batch
                ON pi_v4_review_candidate (batch_id, attr_code, brand_scope)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_vote
                ON pi_v4_review_candidate (profile_id, vote_status, review_status, distinct_item_count DESC, id ASC)
            """
        )

        cols = self._table_columns(conn, "pi_v4_review_candidate")
        for name, spec in {
            "queue_section": "TEXT NOT NULL DEFAULT 'abstain'",
            "sample_count": "INTEGER NOT NULL DEFAULT 0",
            "row_version": "INTEGER NOT NULL DEFAULT 1",
            "decision_operator_type": "TEXT",
            "spot_check_status": "TEXT NOT NULL DEFAULT 'not_required'",
            "spot_checked_by": "TEXT",
            "spot_checked_at": "TEXT",
        }.items():
            if name not in cols:
                conn.execute(f"ALTER TABLE pi_v4_review_candidate ADD COLUMN {name} {spec}")
        if "queue_section" not in cols:
            self.refresh_candidate_sections(conn)
            conn.execute("""UPDATE pi_v4_review_candidate SET decision_operator_type='ai',
                spot_check_status=CASE WHEN review_status='approved' THEN 'pending_spot_check'
                ELSE 'not_required' END WHERE decision_operator IS NOT NULL""")
        for suffix, columns in {
            "sec_cnt": "queue_section,review_status,distinct_item_count DESC,id",
            "sec_attr_brand": "queue_section,attr_code,brand_scope",
            "batch_sec": "batch_id,queue_section,review_status",
            "unpub_approved": "review_status,decided_release_id,target_concept_id",
            "spot_check": "spot_check_status,review_status,queue_section",
        }.items():
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_pi_v4_cand_{suffix} ON pi_v4_review_candidate(profile_id,{columns})"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pi_jobs_profile_ds_rule ON pi_jobs(profile_id,dataset_name,rule_id,created_at DESC)"
        )
        conn.execute("""
CREATE TABLE IF NOT EXISTS pi_v4_profile_concepts (
    concept_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
    attr_code TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    normalized_canonical_name TEXT NOT NULL,
    brand_scope TEXT NOT NULL DEFAULT '',
    applicable_categories_json TEXT NOT NULL DEFAULT '[]',
    allowed_fields_json TEXT NOT NULL DEFAULT '[]',
    granularity TEXT NOT NULL DEFAULT 'coarse',
    status TEXT NOT NULL DEFAULT 'staged' CHECK(status IN ('staged','active','withdrawn')),   -- 'staged' | 'active' | 'withdrawn'
    revision INTEGER NOT NULL DEFAULT 1,
    source_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    created_operator TEXT NOT NULL,
    created_operator_type TEXT NOT NULL DEFAULT 'human',
    created_operator_source TEXT NOT NULL DEFAULT 'local_unauthenticated',
    created_authenticated INTEGER NOT NULL DEFAULT 0,
    created_reason TEXT NOT NULL,
    created_idempotency_key TEXT NOT NULL,
    created_base_release_id TEXT,
    introduced_release_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
""")
        conn.execute("""
-- 仅对在役或待发布（staged/active）概念强制重名唯一，允许 withdrawn 复用与回滚再启用
CREATE UNIQUE INDEX IF NOT EXISTS uq_pi_v4_pconcepts_live_name
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, normalized_canonical_name)
    WHERE status IN ('staged', 'active')
""")
        conn.execute("""
CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_scope
    ON pi_v4_profile_concepts (profile_id, attr_code, brand_scope, status)
""")
        conn.execute("""
CREATE INDEX IF NOT EXISTS idx_pi_v4_pconcepts_idem
    ON pi_v4_profile_concepts (profile_id, created_idempotency_key)
""")

        conn.execute("""CREATE TABLE IF NOT EXISTS pi_profile_state_seq(
            profile_id TEXT PRIMARY KEY, change_seq INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID""")
        conn.execute("INSERT OR IGNORE INTO pi_profile_state_seq SELECT id,1 FROM pi_profiles")
        bump = "UPDATE pi_profile_state_seq SET change_seq=change_seq+1 WHERE profile_id="
        for table in (
            "pi_profiles",
            "pi_items",
            "pi_item_observations",
            "pi_attr_groups",
            "pi_attr_aliases",
            "pi_v4_group_totals",
            "pi_tree_nodes",
            "pi_attributes",
            "pi_dataset_bindings",
            "pi_v4_release",
            "pi_v4_review_candidate",
            "pi_v4_profile_concepts",
            "pi_jobs",
        ):
            events = {
                "INSERT": bump + "NEW.profile_id;",
                "DELETE": bump + "OLD.profile_id;",
                "UPDATE": bump + "NEW.profile_id;" + bump + "OLD.profile_id AND OLD.profile_id IS NOT NEW.profile_id;",
            }
            if table == "pi_profiles":
                events = {
                    "INSERT": "INSERT OR IGNORE INTO pi_profile_state_seq VALUES(NEW.id,1);",
                    "DELETE": "DELETE FROM pi_profile_state_seq WHERE profile_id=OLD.id;",
                    "UPDATE": """DELETE FROM pi_profile_state_seq WHERE profile_id=OLD.id AND OLD.id != NEW.id;
                        INSERT INTO pi_profile_state_seq VALUES(NEW.id,1)
                        ON CONFLICT(profile_id) DO UPDATE SET change_seq=change_seq+1;""",
                }
            for event, sql in events.items():
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS trg_seq_{table}_{event} AFTER {event} ON {table} BEGIN {sql} END"
                )

        # M3 is part of the same migration transaction as the M2.5 triggers.
        # Inbox and stream metadata must never invalidate a release preview.
        for table, additions in {
            "pi_items": {
                "v4_row_version": "INTEGER NOT NULL DEFAULT 0",
                "v4_input_digest": "TEXT",
                "v4_seen_revision": "TEXT",
                "v4_seen_digest": "TEXT",
            },
            "pi_jobs": {"v4_kind": "TEXT", "v4_run_token": "TEXT", "v4_next_job_id": "TEXT"},
        }.items():
            columns = self._table_columns(conn, table)
            for column, spec in additions.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_config_aliases
                      ON pi_attr_aliases(profile_id,group_id,id) WHERE source='config'""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_active_jobs ON pi_jobs(status,created_at,id)
                      WHERE v4_kind IS NOT NULL AND status IN ('queued','running')""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pi_v4_inbox(
            ticket_id TEXT NOT NULL, part_no INTEGER NOT NULL,
            profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
            binding_id TEXT, kind TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL,
            stream_key TEXT, record_id TEXT, round_id TEXT, job_id TEXT, block_no INTEGER,
            PRIMARY KEY(ticket_id,part_no)) WITHOUT ROWID""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_inbox_queue
            ON pi_v4_inbox(profile_id,kind,created_at,ticket_id,part_no)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_inbox_debt
            ON pi_v4_inbox(stream_key,record_id,kind) WHERE record_id IS NOT NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_inbox_watermark
            ON pi_v4_inbox(stream_key,kind,created_at,ticket_id)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_inbox_round
            ON pi_v4_inbox(round_id,kind) WHERE round_id IS NOT NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_inbox_job
            ON pi_v4_inbox(job_id,block_no) WHERE job_id IS NOT NULL""")
        conn.execute("""CREATE TABLE IF NOT EXISTS pi_v4_streams(
            stream_key TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
            binding_id TEXT NOT NULL, dataset_name TEXT NOT NULL, rule_id TEXT, contract_json TEXT NOT NULL,
            baseline_high_json TEXT, baseline_job_id TEXT, committed_after_json TEXT,
            owner_job_id TEXT, scan_owner_id TEXT, scanned_round_id TEXT, settled_round_id TEXT,
            next_due_at TEXT, wake_at TEXT) WITHOUT ROWID""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_v4_stream_binding
            ON pi_v4_streams(profile_id,binding_id)""")

    @staticmethod
    def refresh_candidate_sections(conn, profile_id=None, batch_id=None):
        from .v4_review_vote import queue_section

        where = " WHERE profile_id=? AND batch_id=?" if profile_id else ""
        rows = conn.execute(
            "SELECT * FROM pi_v4_review_candidate" + where, (profile_id, batch_id) if profile_id else ()
        )
        changes = []
        for row in rows:
            cand = ProductIntelStore._row_to_review_candidate(row)
            changes.append((queue_section(cand), len(cand["representativeSamples"] or []), row["id"]))
        conn.executemany("UPDATE pi_v4_review_candidate SET queue_section=?,sample_count=? WHERE id=?", changes)

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_settings(self, *, include_secrets: bool = False) -> dict[str, Any]:
        with self._borrow_readonly_conn() as conn:
            return self.settings_from_conn(conn, include_secrets=include_secrets)

    @staticmethod
    def settings_from_conn(conn, *, include_secrets: bool = False) -> dict[str, Any]:
        row = conn.execute("SELECT config_json, updated_at FROM pi_settings WHERE id = 'default'").fetchone()
        merged = deepcopy(DEFAULT_MODEL_SETTINGS)
        updated_at = None
        if row is not None:
            saved = _json_loads(row["config_json"], {})
            updated_at = row["updated_at"]
            for section in ("defaultModel", "advancedModel", "embeddingModel", "imageBudget"):
                if isinstance(saved.get(section), dict):
                    merged[section].update(saved[section])
            if saved.get("engineMode") in ("v2", "v3", "v4"):
                merged["engineMode"] = saved["engineMode"]
            if saved.get("disableCpuRules") is not None:
                merged["disableCpuRules"] = bool(saved["disableCpuRules"])
            if saved.get("singlePassVlm") is not None:
                merged["singlePassVlm"] = bool(saved["singlePassVlm"])
            if saved.get("singlePassAuditMode") in ("strict", "fast"):
                merged["singlePassAuditMode"] = saved["singlePassAuditMode"]
            if saved.get("imageMaxEdgePx") is not None:
                try:
                    merged["imageMaxEdgePx"] = max(256, min(2048, int(saved["imageMaxEdgePx"])))
                except (TypeError, ValueError):
                    pass
        merged.setdefault("engineMode", "v2")
        merged.setdefault("disableCpuRules", False)
        merged.setdefault("singlePassVlm", False)
        merged.setdefault("singlePassAuditMode", "strict")
        merged.setdefault("imageMaxEdgePx", 1024)

        if not include_secrets:
            for section in ("defaultModel", "advancedModel", "embeddingModel"):
                sec = merged[section]
                raw_key = str(sec.get("apiKey") or "")
                sec["hasApiKey"] = bool(raw_key.strip())
                sec["apiKeyMasked"] = _mask_secret(raw_key)
                sec["apiKey"] = ""
        merged["updatedAt"] = updated_at
        return merged

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings(include_secrets=True)
        current.pop("updatedAt", None)

        for section in ("defaultModel", "advancedModel", "embeddingModel", "imageBudget"):
            sec_patch = patch.get(section)
            if not isinstance(sec_patch, dict):
                continue
            target = current[section]
            clear_key = bool(sec_patch.get("clearApiKey"))
            for key, value in sec_patch.items():
                if key in ("clearApiKey", "hasApiKey", "apiKeyMasked"):
                    continue
                if key == "apiKey":
                    if clear_key:
                        target["apiKey"] = ""
                    elif value is not None and str(value).strip() != "":
                        # Ignore masked placeholder round-trips
                        if "***" not in str(value):
                            target["apiKey"] = str(value).strip()
                    continue
                if value is not None:
                    target[key] = value
            if clear_key and "apiKey" in target:
                target["apiKey"] = ""

        if patch.get("engineMode") in ("v2", "v3", "v4"):
            current["engineMode"] = patch["engineMode"]
        if patch.get("disableCpuRules") is not None:
            current["disableCpuRules"] = bool(patch["disableCpuRules"])
        if patch.get("singlePassVlm") is not None:
            current["singlePassVlm"] = bool(patch["singlePassVlm"])
        if patch.get("singlePassAuditMode") in ("strict", "fast"):
            current["singlePassAuditMode"] = patch["singlePassAuditMode"]
        if patch.get("imageMaxEdgePx") is not None:
            current["imageMaxEdgePx"] = max(256, min(2048, int(patch["imageMaxEdgePx"])))

        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_settings (id, config_json, updated_at)
                VALUES ('default', ?, ?)
                ON CONFLICT(id) DO UPDATE SET config_json = excluded.config_json, updated_at = excluded.updated_at
                """,
                (_json_dumps(current), now),
            )
        self._notify("settings_updated", "default")
        return self.get_settings(include_secrets=False)

    # ------------------------------------------------------------------
    # Profiles & Attributes
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_attribute(row: sqlite3.Row) -> dict[str, Any]:
        gcfg = _json_loads(row["grouping_config_json"], {})
        raw_strategy = str(row["extraction_strategy"] or "").strip()
        if raw_strategy not in ("standard_guided", "exact_code", "raw_only"):
            raw_strategy = legacy_grouping_mode_to_strategy(row["grouping_mode"], row["value_type"])
        scope_codes = _clean_str_list(_json_loads(row["scope_attr_codes_json"], []))
        if not scope_codes:
            legacy_scope = str(gcfg.get("scopeAttrCode") or "").strip()
            if legacy_scope:
                scope_codes = [legacy_scope]
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
            "nodeId": row["node_id"],
            "code": row["code"],
            "label": row["label"],
            "description": row["description"],
            "extractionHint": row["extraction_hint"],
            "required": bool(row["required"]),
            "multiValue": bool(row["multi_value"]),
            "enabled": bool(row["enabled"]),
            "sortOrder": int(row["sort_order"]),
            "valueType": row["value_type"],
            "parseConfig": _json_loads(row["parse_config_json"], {}),
            "imagePolicy": row["image_policy"],
            "imageConfig": _json_loads(row["image_config_json"], {}),
            "extractionStrategy": raw_strategy,
            "maxGroupsPerCall": int(row["max_groups_per_call"] or 40),
            "autoAliasEnabled": bool(row["auto_alias_enabled"]),
            "autoAliasMaxLen": int(row["auto_alias_max_len"] or 20),
            "scopeAttrCodes": scope_codes,
            "sourceFieldHints": _clean_str_list(_json_loads(row["source_field_hints_json"], [])),
            "groupingMode": row["grouping_mode"],
            "groupingConfig": gcfg,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def _load_profile_attributes(self, conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM pi_attributes
            WHERE profile_id = ?
            ORDER BY sort_order ASC, created_at ASC
            """,
            (profile_id,),
        ).fetchall()
        return [self._row_to_attribute(r) for r in rows]

    def _effective_attributes(self, conn: sqlite3.Connection, profile_id: str) -> list[dict[str, Any]]:
        chain: list[str] = []
        visited: set[str] = set()
        cur: str | None = profile_id
        while cur and cur not in visited:
            visited.add(cur)
            row = conn.execute("SELECT id, parent_profile_id FROM pi_profiles WHERE id = ?", (cur,)).fetchone()
            if row is None:
                break
            chain.append(row["id"])
            cur = row["parent_profile_id"]
        chain.reverse()  # root ancestor first, child overrides last
        by_code: dict[str, dict[str, Any]] = {}
        for pid in chain:
            # Prefer root node definition as canonical profile-level entry when multiple tree nodes override a code
            root_row = conn.execute(
                "SELECT id FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id IS NULL LIMIT 1",
                (pid,),
            ).fetchone()
            root_id = str(root_row["id"]) if root_row else None
            attrs = self._load_profile_attributes(conn, pid)
            attrs.sort(key=lambda a: (0 if a.get("nodeId") == root_id else 1, int(a.get("sortOrder", 0)), str(a.get("code", ""))))
            for attr in attrs:
                if attr["code"] in by_code and pid == profile_id and by_code[attr["code"]].get("nodeId") == root_id:
                    continue
                item = dict(attr)
                item["inherited"] = pid != profile_id
                by_code[attr["code"]] = item
        result = list(by_code.values())
        result.sort(key=lambda a: (int(a.get("sortOrder", 0)), str(a.get("code", ""))))
        return result

    def _row_to_profile(self, conn: sqlite3.Connection, row: sqlite3.Row, *, include_attributes: bool = True) -> dict[str, Any]:
        pid = row["id"]
        root_row = conn.execute(
            "SELECT id FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id IS NULL LIMIT 1",
            (pid,),
        ).fetchone()
        totals_buckets = self._fetch_attr_totals_conn(conn, profile_id=pid, exclude_merged=True)
        if totals_buckets is not None:
            group_count_val = sum(cnt for _, cnt in totals_buckets)
            pending_buckets = self._fetch_attr_totals_conn(conn, profile_id=pid, status="pending") or []
            pending_group_count_val = sum(cnt for _, cnt in pending_buckets)
            counts = conn.execute(
                """
                SELECT
                    (SELECT count(*) FROM pi_attributes WHERE profile_id = ?) AS own_attr_count,
                    (SELECT count(*) FROM pi_tree_nodes WHERE profile_id = ?) AS node_count,
                    (SELECT count(*) FROM pi_discoveries WHERE profile_id = ? AND status = 'open') AS open_discovery_count,
                    (SELECT count(*) FROM pi_items WHERE profile_id = ?) AS item_count
                """,
                (pid, pid, pid, pid),
            ).fetchone()
        else:
            counts = conn.execute(
                """
                SELECT
                    (SELECT count(*) FROM pi_attributes WHERE profile_id = ?) AS own_attr_count,
                    (SELECT count(*) FROM pi_tree_nodes WHERE profile_id = ?) AS node_count,
                    (SELECT count(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged') AS group_count,
                    (SELECT count(*) FROM pi_attr_groups WHERE profile_id = ? AND status = 'pending') AS pending_group_count,
                    (SELECT count(*) FROM pi_discoveries WHERE profile_id = ? AND status = 'open') AS open_discovery_count,
                    (SELECT count(*) FROM pi_items WHERE profile_id = ?) AS item_count
                """,
                (pid, pid, pid, pid, pid, pid),
            ).fetchone()
            group_count_val = int(counts["group_count"])
            pending_group_count_val = int(counts["pending_group_count"])
        row_keys = row.keys()
        data: dict[str, Any] = {
            "id": pid,
            "rootNodeId": root_row["id"] if root_row else None,
            "name": row["name"],
            "description": row["description"],
            "parentProfileId": row["parent_profile_id"],
            "discoverUndiscovered": bool(row["discover_undiscovered"]),
            "ignoredDiscoveryKeys": _json_loads(row["ignored_discovery_keys_json"], []),
            "activeReleaseId": row["active_release_id"] if "active_release_id" in row_keys else None,
            "maintenanceJobId": row["maintenance_job_id"] if "maintenance_job_id" in row_keys else None,
            "version": int(row["version"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "stats": {
                "ownAttributeCount": int(counts["own_attr_count"]),
                "nodeCount": int(counts["node_count"]),
                "groupCount": int(group_count_val),
                "pendingGroupCount": int(pending_group_count_val),
                "openDiscoveryCount": int(counts["open_discovery_count"]),
                "itemCount": int(counts["item_count"]),
            },
        }
        if include_attributes:
            data["attributes"] = self._load_profile_attributes(conn, pid)
            data["effectiveAttributes"] = self._effective_attributes(conn, pid)
        return data

    def list_profiles(self, *, include_attributes: bool = True) -> list[dict[str, Any]]:
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                rows = conn.execute("SELECT * FROM pi_profiles ORDER BY updated_at DESC, created_at DESC").fetchall()
                return [self._row_to_profile(conn, r, include_attributes=include_attributes) for r in rows]
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
                if row is None:
                    raise KeyError(f"Profile not found: {profile_id}")
                return self._row_to_profile(conn, row, include_attributes=True)
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    def create_profile(
        self,
        *,
        name: str,
        description: str = "",
        parent_profile_id: str | None = None,
        discover_undiscovered: bool = True,
        ignored_discovery_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Profile name cannot be empty.")
        now = utc_now_iso()
        pid = f"prof_{uuid.uuid4().hex[:10]}"
        ignored = [str(k).strip() for k in (ignored_discovery_keys or []) if str(k).strip()]
        with self._lock, closing(self._connect()) as conn, conn:
            if parent_profile_id:
                parent = conn.execute("SELECT id FROM pi_profiles WHERE id = ?", (parent_profile_id,)).fetchone()
                if parent is None:
                    raise KeyError(f"Parent profile not found: {parent_profile_id}")
            conn.execute(
                """
                INSERT INTO pi_profiles (
                    id, name, description, parent_profile_id, discover_undiscovered,
                    ignored_discovery_keys_json, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (pid, clean_name, description.strip(), parent_profile_id, int(discover_undiscovered), _json_dumps(ignored), now, now),
            )
            self._ensure_root_node_conn(conn, pid, now=now)
            row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (pid,)).fetchone()
            result = self._row_to_profile(conn, row, include_attributes=True)
        self._notify("profile_created", pid)
        return result

    def update_profile(
        self,
        profile_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        parent_profile_id: str | None = None,
        clear_parent_profile: bool = False,
        discover_undiscovered: bool | None = None,
        ignored_discovery_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if row is None:
                raise KeyError(f"Profile not found: {profile_id}")

            next_parent = None if clear_parent_profile else (parent_profile_id if parent_profile_id is not None else row["parent_profile_id"])
            if next_parent:
                if next_parent == profile_id:
                    raise ValueError("Profile cannot inherit from itself.")
                # Cycle guard
                cur = next_parent
                seen = {profile_id}
                while cur:
                    if cur in seen:
                        raise ValueError("Circular profile inheritance detected.")
                    seen.add(cur)
                    p_row = conn.execute("SELECT parent_profile_id FROM pi_profiles WHERE id = ?", (cur,)).fetchone()
                    if p_row is None:
                        raise KeyError(f"Parent profile not found: {next_parent}")
                    cur = p_row["parent_profile_id"]

            next_name = name.strip() if name is not None else row["name"]
            if not next_name:
                raise ValueError("Profile name cannot be empty.")
            next_desc = description.strip() if description is not None else row["description"]
            next_disc = int(discover_undiscovered) if discover_undiscovered is not None else int(row["discover_undiscovered"])
            next_ignored = (
                _json_dumps([str(k).strip() for k in ignored_discovery_keys if str(k).strip()])
                if ignored_discovery_keys is not None
                else row["ignored_discovery_keys_json"]
            )
            next_ver = int(row["version"]) + 1
            conn.execute(
                """
                UPDATE pi_profiles
                SET name = ?, description = ?, parent_profile_id = ?,
                    discover_undiscovered = ?, ignored_discovery_keys_json = ?,
                    version = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_name, next_desc, next_parent, next_disc, next_ignored, next_ver, now, profile_id),
            )
            updated = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            result = self._row_to_profile(conn, updated, include_attributes=True)
        self._notify("profile_updated", profile_id)
        return result

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            cur = conn.execute("DELETE FROM pi_profiles WHERE id = ?", (profile_id,))
            deleted = cur.rowcount > 0
            if deleted:
                self._v4_ensured_totals_profiles.discard(profile_id)
                self._v4_ensured_releases = {k for k in self._v4_ensured_releases if k[0] != profile_id}
        if deleted:
            self._notify("profile_deleted", profile_id)
        return deleted

    def _bump_profile_version(self, conn: sqlite3.Connection, profile_id: str, now: str) -> None:
        conn.execute(
            "UPDATE pi_profiles SET version = version + 1, updated_at = ? WHERE id = ?",
            (now, profile_id),
        )

    def upsert_attribute(self, profile_id: str, data: dict[str, Any]) -> dict[str, Any]:
        code = slugify_code(str(data.get("code") or ""), fallback="attr")
        label = str(data.get("label") or "").strip() or code
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            prof = conn.execute("SELECT id FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prof is None:
                raise KeyError(f"Profile not found: {profile_id}")

            root_node = self._ensure_root_node_conn(conn, profile_id, now=now)
            existing = None
            attr_id = str(data.get("id") or "").strip()
            if attr_id:
                existing = conn.execute(
                    "SELECT * FROM pi_attributes WHERE id = ? AND profile_id = ?",
                    (attr_id, profile_id),
                ).fetchone()

            raw_node_id = str(data.get("nodeId") or "").strip()
            if raw_node_id:
                node_row = conn.execute(
                    "SELECT id FROM pi_tree_nodes WHERE id = ? AND profile_id = ?",
                    (raw_node_id, profile_id),
                ).fetchone()
                if node_row is None:
                    raise KeyError(f"Tree node not found in profile: {raw_node_id}")
                target_node_id = str(node_row["id"])
            elif existing is not None and existing["node_id"]:
                target_node_id = str(existing["node_id"])
            else:
                target_node_id = str(root_node["id"])

            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM pi_attributes WHERE profile_id = ? AND node_id = ? AND code = ?",
                    (profile_id, target_node_id, code),
                ).fetchone()

            value_type = str(data.get("valueType") or (existing["value_type"] if existing is not None else "text"))

            # Older attribute clients submit only their own form controls.
            # Preserve declarative V4 rules (including the root snapshot) on
            # partial edits. Full definitions can still replace individual rules.
            if existing is not None and _json_loads(existing["grouping_config_json"], {}).get("archetype"):
                data = dict(data)
                for key, column in (("parseConfig", "parse_config_json"), ("imageConfig", "image_config_json"),
                                    ("groupingConfig", "grouping_config_json")):
                    if data.get(key) is not None:
                        previous = _json_loads(existing[column], {})
                        # JSON.stringify writes integral floats as integers. Reuse
                        # unchanged subtrees so signed snapshot digests survive.
                        for name, value in data[key].items():
                            if value is None:
                                # Explicitly cleared form control. Omitted keys survive partial edits.
                                previous.pop(name, None)
                            elif name not in previous or previous[name] != value:
                                previous[name] = value
                        data[key] = previous

            has_explicit_strategy = "extractionStrategy" in data and data.get("extractionStrategy") is not None
            has_explicit_legacy = "groupingMode" in data and data.get("groupingMode") is not None

            if has_explicit_strategy:
                strategy = str(data["extractionStrategy"]).strip()
                if strategy not in ("standard_guided", "exact_code", "raw_only"):
                    raise ValueError(f"Unsupported extractionStrategy: {strategy}")
                grouping_mode = (
                    str(data["groupingMode"]).strip()
                    if has_explicit_legacy
                    else strategy_to_legacy_grouping_mode(strategy)
                )
            elif has_explicit_legacy:
                grouping_mode = str(data["groupingMode"]).strip()
                strategy = legacy_grouping_mode_to_strategy(grouping_mode, value_type)
            elif existing is not None:
                strategy = str(existing["extraction_strategy"] or "").strip() or legacy_grouping_mode_to_strategy(
                    existing["grouping_mode"], value_type
                )
                grouping_mode = str(existing["grouping_mode"] or strategy_to_legacy_grouping_mode(strategy))
            else:
                strategy = "raw_only" if value_type in ("numeric", "composite") else "standard_guided"
                grouping_mode = strategy_to_legacy_grouping_mode(strategy)

            # Grouping config & scope codes sync
            if data.get("groupingConfig") is not None:
                gcfg = dict(data["groupingConfig"])
            elif existing is not None:
                gcfg = _json_loads(existing["grouping_config_json"], {})
            else:
                gcfg = {}

            if "scopeAttrCodes" in data and data.get("scopeAttrCodes") is not None:
                scope_codes = _clean_str_list(data["scopeAttrCodes"])
                if len(scope_codes) == 1:
                    gcfg["scopeAttrCode"] = scope_codes[0]
                elif len(scope_codes) == 0:
                    gcfg.pop("scopeAttrCode", None)
                else:
                    gcfg["scopeAttrCode"] = scope_codes[0]
            elif "groupingConfig" in data and data.get("groupingConfig") is not None:
                legacy_scope = str(gcfg.get("scopeAttrCode") or "").strip()
                if legacy_scope:
                    scope_codes = [legacy_scope]
                elif existing is not None:
                    scope_codes = _clean_str_list(_json_loads(existing["scope_attr_codes_json"], []))
                else:
                    scope_codes = []
            elif existing is not None:
                scope_codes = _clean_str_list(_json_loads(existing["scope_attr_codes_json"], []))
            else:
                scope_codes = []

            if "sourceFieldHints" in data and data.get("sourceFieldHints") is not None:
                source_hints = _clean_str_list(data["sourceFieldHints"])
            elif existing is not None:
                source_hints = _clean_str_list(_json_loads(existing["source_field_hints_json"], []))
            else:
                source_hints = []

            if "maxGroupsPerCall" in data and data.get("maxGroupsPerCall") is not None:
                max_groups = max(5, min(200, int(data["maxGroupsPerCall"])))
            elif existing is not None:
                max_groups = max(5, min(200, int(existing["max_groups_per_call"] or 40)))
            else:
                max_groups = 40

            if "autoAliasEnabled" in data and data.get("autoAliasEnabled") is not None:
                auto_alias_enabled = int(bool(data["autoAliasEnabled"]))
            elif existing is not None:
                auto_alias_enabled = int(bool(existing["auto_alias_enabled"]))
            else:
                auto_alias_enabled = 1

            if "autoAliasMaxLen" in data and data.get("autoAliasMaxLen") is not None:
                auto_alias_max_len = max(1, min(200, int(data["autoAliasMaxLen"])))
            elif existing is not None:
                auto_alias_max_len = max(1, min(200, int(existing["auto_alias_max_len"] or 20)))
            else:
                auto_alias_max_len = 20

            if existing is None:
                new_id = attr_id or f"attr_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO pi_attributes (
                        id, profile_id, node_id, code, label, description, extraction_hint,
                        required, multi_value, enabled, sort_order,
                        value_type, parse_config_json, image_policy, image_config_json,
                        grouping_mode, grouping_config_json,
                        extraction_strategy, max_groups_per_call, auto_alias_enabled,
                        auto_alias_max_len, scope_attr_codes_json, source_field_hints_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id,
                        profile_id,
                        target_node_id,
                        code,
                        label,
                        str(data.get("description") or "").strip(),
                        str(data.get("extractionHint") or "").strip(),
                        int(bool(data.get("required", False))),
                        int(bool(data.get("multiValue", False))),
                        int(bool(data.get("enabled", True))),
                        int(data.get("sortOrder", 0)),
                        value_type,
                        _json_dumps(data.get("parseConfig") or {}),
                        str(data.get("imagePolicy") or "never"),
                        _json_dumps(data.get("imageConfig") or {}),
                        grouping_mode,
                        _json_dumps(gcfg),
                        strategy,
                        max_groups,
                        auto_alias_enabled,
                        auto_alias_max_len,
                        _json_dumps(scope_codes),
                        _json_dumps(source_hints),
                        now,
                        now,
                    ),
                )
                target_id = new_id
            else:
                target_id = existing["id"]
                try:
                    conn.execute(
                        """
                        UPDATE pi_attributes
                        SET node_id = ?, code = ?, label = ?, description = ?, extraction_hint = ?,
                            required = ?, multi_value = ?, enabled = ?, sort_order = ?,
                            value_type = ?, parse_config_json = ?, image_policy = ?, image_config_json = ?,
                            grouping_mode = ?, grouping_config_json = ?,
                            extraction_strategy = ?, max_groups_per_call = ?, auto_alias_enabled = ?,
                            auto_alias_max_len = ?, scope_attr_codes_json = ?, source_field_hints_json = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            target_node_id,
                            code,
                            label,
                            str(data.get("description") if data.get("description") is not None else existing["description"]).strip(),
                            str(data.get("extractionHint") if data.get("extractionHint") is not None else existing["extraction_hint"]).strip(),
                            int(bool(data["required"])) if "required" in data and data["required"] is not None else int(existing["required"]),
                            int(bool(data["multiValue"])) if "multiValue" in data and data["multiValue"] is not None else int(existing["multi_value"]),
                            int(bool(data["enabled"])) if "enabled" in data and data["enabled"] is not None else int(existing["enabled"]),
                            int(data["sortOrder"]) if "sortOrder" in data and data["sortOrder"] is not None else int(existing["sort_order"]),
                            value_type,
                            _json_dumps(data["parseConfig"]) if data.get("parseConfig") is not None else existing["parse_config_json"],
                            str(data["imagePolicy"]) if data.get("imagePolicy") else existing["image_policy"],
                            _json_dumps(data["imageConfig"]) if data.get("imageConfig") is not None else existing["image_config_json"],
                            grouping_mode,
                            _json_dumps(gcfg),
                            strategy,
                            max_groups,
                            auto_alias_enabled,
                            auto_alias_max_len,
                            _json_dumps(scope_codes),
                            _json_dumps(source_hints),
                            now,
                            target_id,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"当前节点下已存在属性编码 '{code}'。") from exc

            self._bump_profile_version(conn, profile_id, now)
            saved = conn.execute("SELECT * FROM pi_attributes WHERE id = ?", (target_id,)).fetchone()
            result = self._row_to_attribute(saved)
        self._notify("attribute_upserted", target_id, {"profileId": profile_id, "code": code, "nodeId": result["nodeId"]})
        return result

    def update_attribute(self, profile_id: str, attr_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            existing = conn.execute(
                "SELECT * FROM pi_attributes WHERE id = ? AND profile_id = ?",
                (attr_id, profile_id),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Attribute not found: {attr_id}")
            cur = self._row_to_attribute(existing)
        merged = {**cur}
        for key, value in patch.items():
            if value is not None:
                merged[key] = value
        # Keep extractionStrategy and legacy groupingMode synchronized when only one is patched
        if "extractionStrategy" in patch and patch["extractionStrategy"] is not None and "groupingMode" not in patch:
            merged["groupingMode"] = strategy_to_legacy_grouping_mode(patch["extractionStrategy"])
        elif "groupingMode" in patch and patch["groupingMode"] is not None and "extractionStrategy" not in patch:
            merged["extractionStrategy"] = legacy_grouping_mode_to_strategy(
                patch["groupingMode"],
                str(merged.get("valueType") or "text"),
            )
        merged["id"] = attr_id
        return self.upsert_attribute(profile_id, merged)

    def delete_attribute(self, profile_id: str, attr_id_or_code: str, *, node_id: str | None = None) -> bool:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            cur = conn.execute(
                "DELETE FROM pi_attributes WHERE profile_id = ? AND id = ?",
                (profile_id, attr_id_or_code),
            )
            deleted = cur.rowcount > 0
            if not deleted:
                if node_id:
                    cur = conn.execute(
                        "DELETE FROM pi_attributes WHERE profile_id = ? AND node_id = ? AND code = ?",
                        (profile_id, node_id, attr_id_or_code),
                    )
                else:
                    cur = conn.execute(
                        "DELETE FROM pi_attributes WHERE profile_id = ? AND code = ?",
                        (profile_id, attr_id_or_code),
                    )
                deleted = cur.rowcount > 0
            if deleted:
                self._bump_profile_version(conn, profile_id, now)
        if deleted:
            self._notify("attribute_deleted", attr_id_or_code, {"profileId": profile_id})
        return deleted

    # ------------------------------------------------------------------
    # Arbitrary N-Level Recursive Routing Tree (`pi_tree_nodes`)
    # ------------------------------------------------------------------

    def _compute_node_depth_conn(self, conn: sqlite3.Connection, node_id: str) -> int:
        depth = 0
        cur_id: str | None = node_id
        visited: set[str] = set()
        while cur_id and cur_id not in visited:
            visited.add(cur_id)
            row = conn.execute("SELECT parent_node_id FROM pi_tree_nodes WHERE id = ?", (cur_id,)).fetchone()
            if row is None or not row["parent_node_id"]:
                break
            depth += 1
            cur_id = str(row["parent_node_id"])
        return depth

    def _row_to_tree_node_base(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        attr_label_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        raw_route_gid = row["route_group_id"]
        resolved_grp = self._resolve_group_row_conn(conn, raw_route_gid) if raw_route_gid else None
        route_attr_code = str(row["route_attr_code"] or "")
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
            "parentNodeId": row["parent_node_id"],
            "name": row["name"],
            "routeAttrCode": route_attr_code,
            "routeAttrLabel": (attr_label_map or {}).get(route_attr_code, route_attr_code) if route_attr_code else "",
            "routeGroupId": resolved_grp["id"] if resolved_grp is not None else raw_route_gid,
            "rawRouteGroupId": raw_route_gid,
            "routeGroupCode": resolved_grp["group_code"] if resolved_grp is not None else None,
            "routeCanonicalName": resolved_grp["canonical_name"] if resolved_grp is not None else None,
            "routeGroupStatus": resolved_grp["status"] if resolved_grp is not None else None,
            "disabledAttrCodes": _clean_str_list(_json_loads(row["disabled_attr_codes_json"], [])),
            "sortOrder": int(row["sort_order"]),
            "enabled": bool(row["enabled"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def get_profile_tree(self, profile_id: str) -> dict[str, Any]:
        def _read_tree(conn: sqlite3.Connection) -> dict[str, Any] | None:
            prof = conn.execute("SELECT id, name, version FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prof is None:
                raise KeyError(f"Profile not found: {profile_id}")

            root_row = conn.execute(
                "SELECT * FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id IS NULL LIMIT 1",
                (profile_id,),
            ).fetchone()
            if root_row is None:
                return None

            node_rows = conn.execute(
                """
                SELECT * FROM pi_tree_nodes
                WHERE profile_id = ?
                ORDER BY sort_order ASC, created_at ASC
                """,
                (profile_id,),
            ).fetchall()
            attr_rows = conn.execute(
                """
                SELECT * FROM pi_attributes
                WHERE profile_id = ?
                ORDER BY sort_order ASC, created_at ASC
                """,
                (profile_id,),
            ).fetchall()

            attrs_by_node: dict[str, list[dict[str, Any]]] = {}
            attr_label_map: dict[str, str] = {}
            root_id = str(root_row["id"])
            for ar in attr_rows:
                ad = self._row_to_attribute(ar)
                nid = str(ad.get("nodeId") or root_id)
                ad["nodeId"] = nid
                attrs_by_node.setdefault(nid, []).append(ad)
                if ad["code"] not in attr_label_map or nid == root_id:
                    attr_label_map[ad["code"]] = ad["label"]

            children_map: dict[str | None, list[sqlite3.Row]] = {}
            for nr in node_rows:
                children_map.setdefault(nr["parent_node_id"], []).append(nr)

            flat_nodes: list[dict[str, Any]] = []
            max_depth = 0

            def _build(
                nr: sqlite3.Row,
                depth: int,
                ancestor_attrs: list[dict[str, Any]],
                ancestor_disabled: set[str],
                breadcrumb: list[dict[str, Any]],
            ) -> dict[str, Any]:
                nonlocal max_depth
                if depth > max_depth:
                    max_depth = depth
                base = self._row_to_tree_node_base(conn, nr, attr_label_map=attr_label_map)
                own_attrs = attrs_by_node.get(nr["id"], [])
                own_codes = {a["code"] for a in own_attrs}
                own_disabled = set(base["disabledAttrCodes"])
                effective_disabled = ancestor_disabled | own_disabled

                # Annotate own attributes with override marker if matching an ancestor attribute
                ancestor_codes = {a["code"] for a in ancestor_attrs}
                annotated_own: list[dict[str, Any]] = []
                for a in own_attrs:
                    copy_a = dict(a)
                    copy_a["overridesAncestor"] = a["code"] in ancestor_codes
                    annotated_own.append(copy_a)

                # Build inherited attributes view (latest ancestor definition wins per code)
                inherited_view: list[dict[str, Any]] = []
                for anc in ancestor_attrs:
                    anc_copy = dict(anc)
                    anc_copy["disabledByThisNode"] = anc["code"] in own_disabled
                    anc_copy["disabledByAncestor"] = anc["code"] in ancestor_disabled
                    anc_copy["overriddenByThisNode"] = anc["code"] in own_codes
                    inherited_view.append(anc_copy)

                cur_path = [*breadcrumb, {"nodeId": nr["id"], "name": nr["name"], "depth": depth}]

                # Propagate merged ancestor attributes to children (own overrides ancestor)
                next_anc_by_code: dict[str, dict[str, Any]] = {a["code"]: a for a in ancestor_attrs}
                for a in own_attrs:
                    propagated = dict(a)
                    propagated["sourceNodeId"] = nr["id"]
                    propagated["sourceNodeName"] = nr["name"]
                    next_anc_by_code[a["code"]] = propagated
                next_anc_list = list(next_anc_by_code.values())
                next_anc_list.sort(key=lambda a: (int(a.get("sortOrder", 0)), str(a.get("code", ""))))

                child_trees = [
                    _build(child_row, depth + 1, next_anc_list, effective_disabled, cur_path)
                    for child_row in children_map.get(nr["id"], [])
                ]

                node_obj: dict[str, Any] = {
                    **base,
                    "depth": depth,
                    "path": cur_path,
                    "attributes": annotated_own,
                    "ownAttributeCount": len(annotated_own),
                    "inheritedAttributes": inherited_view,
                    "effectiveDisabledAttrCodes": sorted(effective_disabled),
                    "children": child_trees,
                }
                flat_nodes.append({k: v for k, v in node_obj.items() if k != "children"})
                return node_obj

            root_tree = _build(root_row, 0, [], set(), [])
            return {
                "profileId": profile_id,
                "profileName": prof["name"],
                "profileVersion": int(prof["version"]),
                "root": root_tree,
                "nodes": flat_nodes,
                "totalNodes": len(flat_nodes),
                "maxDepth": max_depth,
            }

        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                tree = _read_tree(conn)
                if tree is not None:
                    return tree
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

        with self._lock, closing(self._connect()) as conn, conn:
            self._ensure_root_node_conn(conn, profile_id)
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                tree = _read_tree(conn)
                if tree is None:
                    raise KeyError(f"Profile not found: {profile_id}")
                return tree
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    def create_tree_node(
        self,
        profile_id: str,
        *,
        parent_node_id: str | None = None,
        name: str = "",
        route_attr_code: str,
        route_group_id: str | None = None,
        new_group_canonical_name: str | None = None,
        route_scope_key: str = "",
        disabled_attr_codes: list[str] | None = None,
        sort_order: int = 0,
        enabled: bool = True,
        target_concept_id: str | None = None,
        value_type: str | None = None,
        natural_key_json: str | None = None,
    ) -> dict[str, Any]:
        clean_route_attr = slugify_code(str(route_attr_code or ""), fallback="")
        if not clean_route_attr:
            raise ValueError("触发属性编码 (routeAttrCode) 不能为空。")
        now = utc_now_iso()
        disabled = _clean_str_list(disabled_attr_codes or [])

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            prof = conn.execute("SELECT id FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prof is None:
                raise KeyError(f"Profile not found: {profile_id}")

            if parent_node_id:
                parent = conn.execute(
                    "SELECT * FROM pi_tree_nodes WHERE id = ? AND profile_id = ?",
                    (parent_node_id, profile_id),
                ).fetchone()
                if parent is None:
                    raise KeyError(f"Parent tree node not found: {parent_node_id}")
            else:
                parent = self._ensure_root_node_conn(conn, profile_id, now=now)

            parent_depth = self._compute_node_depth_conn(conn, parent["id"])
            if parent_depth + 1 > MAX_TREE_DEPTH:
                raise ValueError(f"路由树层级不能超过 {MAX_TREE_DEPTH} 层。")

            resolved_grp: sqlite3.Row | None = None
            if route_group_id:
                raw_grp = conn.execute(
                    "SELECT * FROM pi_attr_groups WHERE id = ? AND profile_id = ?",
                    (route_group_id, profile_id),
                ).fetchone()
                if raw_grp is None:
                    raise KeyError(f"Route group not found: {route_group_id}")
                resolved_grp = self._resolve_group_row_conn(conn, raw_grp["id"])
                if resolved_grp is None:
                    raise KeyError(f"Route group not found: {route_group_id}")
                if resolved_grp["attr_code"] != clean_route_attr:
                    raise ValueError(
                        f"路由属性组属于 '{resolved_grp['attr_code']}'，与触发属性 '{clean_route_attr}' 不匹配。"
                    )
            elif new_group_canonical_name and new_group_canonical_name.strip():
                canon = new_group_canonical_name.strip()
                norm = normalize_alias_key(canon)
                scope = str(route_scope_key or "").strip()
                existing_alias = conn.execute(
                    """
                    SELECT group_id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, clean_route_attr, scope, norm),
                ).fetchone()
                if existing_alias is not None:
                    resolved_grp = self._resolve_group_row_conn(conn, existing_alias["group_id"])
                    if resolved_grp is not None and target_concept_id and not resolved_grp["target_concept_id"]:
                        conn.execute(
                            """
                            UPDATE pi_attr_groups
                            SET target_concept_id = ?, value_type = COALESCE(value_type, ?),
                                natural_key_json = COALESCE(natural_key_json, ?), updated_at = ?
                            WHERE id = ?
                            """,
                            (target_concept_id, value_type, natural_key_json, now, resolved_grp["id"]),
                        )
                        resolved_grp = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (resolved_grp["id"],)).fetchone()
                else:
                    gid = f"grp_{uuid.uuid4().hex[:10]}"
                    gcode = self._generate_group_code(conn, profile_id, clean_route_attr, scope)
                    conn.execute(
                        """
                        INSERT INTO pi_attr_groups (
                            id, profile_id, attr_code, scope_key, group_code, canonical_name,
                            status, target_concept_id, value_type, natural_key_json,
                            merged_into_group_id, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, NULL, 1, ?, ?)
                        """,
                        (gid, profile_id, clean_route_attr, scope, gcode, canon, target_concept_id, value_type, natural_key_json, now, now),
                    )
                    self._adjust_v4_group_total_if_seeded_conn(
                        conn,
                        profile_id=profile_id,
                        attr_code=clean_route_attr,
                        status="active",
                        delta=1,
                        now=now,
                    )
                    if norm:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO pi_attr_aliases (
                                id, profile_id, attr_code, scope_key, group_id,
                                raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 1, ?, ?)
                            """,
                            (f"als_{uuid.uuid4().hex[:10]}", profile_id, clean_route_attr, scope, gid, canon, norm, now, now),
                        )
                    resolved_grp = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (gid,)).fetchone()
            else:
                raise ValueError("必须指定已有路由属性组 (routeGroupId) 或输入新标准词 (newGroupCanonicalName)。")

            assert resolved_grp is not None
            effective_gid = str(resolved_grp["id"])

            # Check duplicate branch under same parent (following merge redirects on existing siblings too!)
            siblings = conn.execute(
                "SELECT id, route_group_id FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id = ? AND route_attr_code = ?",
                (profile_id, parent["id"], clean_route_attr),
            ).fetchall()
            for sib in siblings:
                sib_resolved = self._resolve_group_row_conn(conn, sib["route_group_id"]) if sib["route_group_id"] else None
                sib_gid = str(sib_resolved["id"]) if sib_resolved is not None else sib["route_group_id"]
                if sib_gid == effective_gid:
                    raise ValueError(f"当前父节点下已存在「{clean_route_attr} = {resolved_grp['canonical_name']}」分支。")

            node_name = name.strip() or str(resolved_grp["canonical_name"])
            nid = f"node_{uuid.uuid4().hex[:10]}"
            try:
                conn.execute(
                    """
                    INSERT INTO pi_tree_nodes (
                        id, profile_id, parent_node_id, name, route_attr_code, route_group_id,
                        disabled_attr_codes_json, sort_order, enabled, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        nid,
                        profile_id,
                        parent["id"],
                        node_name,
                        clean_route_attr,
                        effective_gid,
                        _json_dumps(disabled),
                        int(sort_order),
                        int(bool(enabled)),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("当前父节点下已存在相同的路由分支。") from exc

            self._bump_profile_version(conn, profile_id, now)
            created_row = conn.execute("SELECT * FROM pi_tree_nodes WHERE id = ?", (nid,)).fetchone()
            result = self._row_to_tree_node_base(conn, created_row)
            result["depth"] = parent_depth + 1
        self._notify("tree_node_created", nid, {"profileId": profile_id, "parentNodeId": parent["id"]})
        return result

    def update_tree_node(
        self,
        profile_id: str,
        node_id: str,
        *,
        name: str | None = None,
        route_attr_code: str | None = None,
        route_group_id: str | None = None,
        disabled_attr_codes: list[str] | None = None,
        sort_order: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            row = conn.execute(
                "SELECT * FROM pi_tree_nodes WHERE id = ? AND profile_id = ?",
                (node_id, profile_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Tree node not found: {node_id}")

            is_root = row["parent_node_id"] is None
            next_name = name.strip() if name is not None else row["name"]
            if not next_name:
                raise ValueError("节点名称不能为空。")
            next_disabled = (
                _clean_str_list(disabled_attr_codes)
                if disabled_attr_codes is not None
                else _clean_str_list(_json_loads(row["disabled_attr_codes_json"], []))
            )
            next_sort = int(sort_order) if sort_order is not None else int(row["sort_order"])
            next_enabled = int(bool(enabled)) if enabled is not None else int(row["enabled"])

            next_route_attr = row["route_attr_code"]
            next_route_gid = row["route_group_id"]

            if not is_root:
                if route_attr_code is not None:
                    clean_attr = slugify_code(route_attr_code, fallback="")
                    if not clean_attr:
                        raise ValueError("触发属性编码不能为空。")
                    next_route_attr = clean_attr
                if route_group_id is not None:
                    raw_grp = conn.execute(
                        "SELECT * FROM pi_attr_groups WHERE id = ? AND profile_id = ?",
                        (route_group_id, profile_id),
                    ).fetchone()
                    if raw_grp is None:
                        raise KeyError(f"Route group not found: {route_group_id}")
                    resolved_grp = self._resolve_group_row_conn(conn, raw_grp["id"])
                    assert resolved_grp is not None
                    if resolved_grp["attr_code"] != next_route_attr:
                        raise ValueError(
                            f"路由属性组属于 '{resolved_grp['attr_code']}'，与触发属性 '{next_route_attr}' 不匹配。"
                        )
                    next_route_gid = str(resolved_grp["id"])

                # Duplicate branch check under same parent
                if route_attr_code is not None or route_group_id is not None:
                    siblings = conn.execute(
                        """
                        SELECT id, route_group_id FROM pi_tree_nodes
                        WHERE profile_id = ? AND parent_node_id = ? AND route_attr_code = ? AND id != ?
                        """,
                        (profile_id, row["parent_node_id"], next_route_attr, node_id),
                    ).fetchall()
                    for sib in siblings:
                        sib_res = self._resolve_group_row_conn(conn, sib["route_group_id"]) if sib["route_group_id"] else None
                        sib_gid = str(sib_res["id"]) if sib_res is not None else sib["route_group_id"]
                        if sib_gid == next_route_gid:
                            raise ValueError("当前父节点下已存在相同的路由分支。")
            else:
                if route_attr_code or route_group_id:
                    raise ValueError("根层节点不支持配置路由触发条件。")

            try:
                conn.execute(
                    """
                    UPDATE pi_tree_nodes
                    SET name = ?, route_attr_code = ?, route_group_id = ?,
                        disabled_attr_codes_json = ?, sort_order = ?, enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_name,
                        next_route_attr,
                        next_route_gid,
                        _json_dumps(next_disabled),
                        next_sort,
                        next_enabled,
                        now,
                        node_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("当前父节点下已存在相同的路由分支。") from exc

            self._bump_profile_version(conn, profile_id, now)
            updated = conn.execute("SELECT * FROM pi_tree_nodes WHERE id = ?", (node_id,)).fetchone()
            result = self._row_to_tree_node_base(conn, updated)
            result["depth"] = self._compute_node_depth_conn(conn, node_id)
        self._notify("tree_node_updated", node_id, {"profileId": profile_id})
        return result

    def delete_tree_node(self, profile_id: str, node_id: str) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            row = conn.execute(
                "SELECT * FROM pi_tree_nodes WHERE id = ? AND profile_id = ?",
                (node_id, profile_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Tree node not found: {node_id}")
            if row["parent_node_id"] is None:
                raise ValueError("根层节点不可删除。")

            # Collect full subtree via BFS
            subtree_ids: list[str] = []
            queue = [node_id]
            seen = {node_id}
            while queue:
                cur = queue.pop(0)
                subtree_ids.append(cur)
                children = conn.execute(
                    "SELECT id FROM pi_tree_nodes WHERE profile_id = ? AND parent_node_id = ?",
                    (profile_id, cur),
                ).fetchall()
                for c in children:
                    cid = str(c["id"])
                    if cid not in seen:
                        seen.add(cid)
                        queue.append(cid)

            ph = ",".join("?" for _ in subtree_ids)
            attr_cnt_row = conn.execute(
                f"SELECT count(*) AS cnt FROM pi_attributes WHERE profile_id = ? AND node_id IN ({ph})",
                [profile_id, *subtree_ids],
            ).fetchone()
            deleted_attr_count = int(attr_cnt_row["cnt"]) if attr_cnt_row else 0

            conn.execute(
                f"DELETE FROM pi_attributes WHERE profile_id = ? AND node_id IN ({ph})",
                [profile_id, *subtree_ids],
            )
            conn.execute("DELETE FROM pi_tree_nodes WHERE id = ? AND profile_id = ?", (node_id, profile_id))
            self._bump_profile_version(conn, profile_id, now)
        self._notify("tree_node_deleted", node_id, {"profileId": profile_id, "deletedNodeCount": len(subtree_ids)})
        return {
            "deletedNodeId": node_id,
            "deletedNodeIds": subtree_ids,
            "deletedNodeCount": len(subtree_ids),
            "deletedAttributeCount": deleted_attr_count,
        }

    # ------------------------------------------------------------------
    # Groups, Aliases, Redirect Chains, Value Cache
    # ------------------------------------------------------------------

    def _resolve_group_row_conn(self, conn: sqlite3.Connection, group_id: str) -> sqlite3.Row | None:
        visited: set[str] = set()
        cur_id: str | None = group_id
        last_row: sqlite3.Row | None = None
        while cur_id and cur_id not in visited:
            visited.add(cur_id)
            row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (cur_id,)).fetchone()
            if row is None:
                return last_row
            last_row = row
            if row["status"] == "merged" and row["merged_into_group_id"]:
                cur_id = row["merged_into_group_id"]
                continue
            return row
        return last_row

    def resolve_group_redirect(self, group_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = self._resolve_group_row_conn(conn, group_id)
            if row is None:
                return None
            return self._row_to_group(conn, row, include_aliases=False)

    def resolve_group_by_code(
        self,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        group_code: str,
    ) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM pi_attr_groups
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?
                """,
                (profile_id, attr_code, scope_key, group_code),
            ).fetchone()
            if row is None:
                return None
            resolved = self._resolve_group_row_conn(conn, row["id"])
            return self._row_to_group(conn, resolved, include_aliases=False) if resolved else None

    @staticmethod
    def _row_to_alias(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "groupId": row["group_id"],
            "rawAlias": row["raw_alias"],
            "normalizedAlias": row["normalized_alias"],
            "source": row["source"],
            "hitCount": int(row["hit_count"] if row["hit_count"] is not None else 1),
            "lastHitAt": row["last_hit_at"],
            "createdAt": row["created_at"],
        }

    def _row_to_group(self, conn: sqlite3.Connection, row: sqlite3.Row, *, include_aliases: bool = True) -> dict[str, Any]:
        gid = row["id"]
        merged_target_code = None
        if row["merged_into_group_id"]:
            t_row = self._resolve_group_row_conn(conn, row["merged_into_group_id"])
            if t_row is not None:
                merged_target_code = t_row["group_code"]
        item: dict[str, Any] = {
            "id": gid,
            "profileId": row["profile_id"],
            "attrCode": row["attr_code"],
            "scopeKey": row["scope_key"],
            "groupCode": row["group_code"],
            "canonicalName": row["canonical_name"],
            "isProfileConcept": str(row["target_concept_id"] or "").startswith("pconcept_"),
            "status": row["status"],
            "mergedIntoGroupId": row["merged_into_group_id"],
            "mergedIntoGroupCode": merged_target_code,
            "version": int(row["version"]),
            "hasEmbedding": bool(row["embedding_json"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        if include_aliases:
            alias_rows = conn.execute(
                "SELECT * FROM pi_attr_aliases WHERE group_id = ? ORDER BY hit_count DESC, created_at ASC",
                (gid,),
            ).fetchall()
            aliases = [self._row_to_alias(a) for a in alias_rows]
            item["aliases"] = aliases
            if "natural_key_json" in row.keys() and row["natural_key_json"] is not None:
                item["hitCount"] = int(row["hit_count"] or 0)
            else:
                obs_row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT o.item_key) AS cnt
                    FROM pi_item_observations o
                    JOIN pi_attr_aliases a ON a.id = o.alias_id
                    WHERE a.group_id = ?
                    """,
                    (gid,),
                ).fetchone()
                obs_cnt = int(obs_row["cnt"]) if obs_row is not None else 0
                if obs_cnt > 0:
                    item["hitCount"] = obs_cnt
                else:
                    item["hitCount"] = sum(int(a.get("hitCount") or 0) for a in aliases)
        return item

    def _generate_group_code(self, conn: sqlite3.Connection, profile_id: str, attr_code: str, scope_key: str) -> str:
        prefix = slugify_code(attr_code, fallback="grp").upper()[:12]
        row = conn.execute(
            "SELECT count(*) AS cnt FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ?",
            (profile_id, attr_code, scope_key),
        ).fetchone()
        idx = int(row["cnt"]) + 1
        while True:
            cand = f"{prefix}_{idx:04d}"
            exists = conn.execute(
                """
                SELECT 1 FROM pi_attr_groups
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?
                """,
                (profile_id, attr_code, scope_key, cand),
            ).fetchone()
            if exists is None:
                return cand
            idx += 1

    def _adjust_v4_group_total_if_seeded_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        attr_code: str,
        status: str,
        delta: int,
        now: str,
    ) -> None:
        """Keep `pi_v4_group_totals` synchronized on legacy/API group mutations when already seeded."""
        if delta == 0 or not profile_id or not attr_code or not status:
            return
        seeded = conn.execute(
            "SELECT 1 FROM pi_v4_group_totals WHERE profile_id = ? LIMIT 1",
            (profile_id,),
        ).fetchone()
        if seeded is None:
            return
        conn.execute(
            """
            INSERT INTO pi_v4_group_totals (profile_id, attr_code, status, group_count, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, attr_code, status)
            DO UPDATE SET group_count = MAX(0, group_count + excluded.group_count), updated_at = excluded.updated_at
            """,
            (profile_id, attr_code, status, int(delta), now),
        )

    def _build_group_list_where(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("g.profile_id = ?")
            params.append(profile_id)
        if attr_code:
            clauses.append("g.attr_code = ?")
            params.append(attr_code)
        if scope_key is not None:
            clauses.append("g.scope_key = ?")
            params.append(scope_key)
        if status and status != "all":
            clauses.append("g.status = ?")
            params.append(status)
            if scope_key is not None and status != "merged":
                # Hint SQLite to match the partial covering index idx_pi_groups_scope_page_not_merged
                clauses.append("g.status != 'merged'")
        elif exclude_merged:
            clauses.append("g.status != 'merged'")
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(g.canonical_name LIKE ? OR g.group_code LIKE ? OR EXISTS ("
                "SELECT 1 FROM pi_attr_aliases a WHERE a.group_id = g.id AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)"
                "))"
            )
            params.extend((like, like, like, like))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def _fetch_attr_totals_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        attr_code: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
    ) -> list[tuple[str, int]] | None:
        """Return ordered `(attr_code, count)` buckets from `pi_v4_group_totals`, or None if unseeded."""
        has_totals = conn.execute(
            "SELECT 1 FROM pi_v4_group_totals WHERE profile_id = ? LIMIT 1",
            (profile_id,),
        ).fetchone()
        if has_totals is None:
            return None
        t_clauses = ["profile_id = ?"]
        t_params: list[Any] = [profile_id]
        if attr_code:
            t_clauses.append("attr_code = ?")
            t_params.append(attr_code)
        if status and status != "all":
            t_clauses.append("status = ?")
            t_params.append(status)
        elif exclude_merged:
            t_clauses.append("status != 'merged'")
        rows = conn.execute(
            f"SELECT attr_code, COALESCE(SUM(group_count), 0) AS cnt "
            f"FROM pi_v4_group_totals WHERE {' AND '.join(t_clauses)} "
            "GROUP BY attr_code ORDER BY attr_code ASC",
            t_params,
        ).fetchall()
        return [(str(r["attr_code"]), int(r["cnt"])) for r in rows if int(r["cnt"]) > 0]

    @staticmethod
    def _build_pk_group_filter(
        *,
        profile_id: str | None,
        attr_code: str | None,
        scope_key: str | None,
        status: str | None,
        exclude_merged: bool,
    ) -> tuple[str, list[Any]]:
        """Build unary-`+` predicates so `WHERE g.id IN (...)` ALWAYS seeks via PRIMARY KEY (id)."""
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("+g.profile_id = ?")
            params.append(profile_id)
        if attr_code:
            clauses.append("+g.attr_code = ?")
            params.append(attr_code)
        if scope_key is not None:
            clauses.append("+g.scope_key = ?")
            params.append(scope_key)
        if status and status != "all":
            clauses.append("+g.status = ?")
            params.append(status)
        elif exclude_merged:
            clauses.append("+g.status != 'merged'")
        return (" AND ".join(clauses), params)

    def _count_groups_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
    ) -> int:
        q = query.strip()
        # Fast O(1) materialized total for single-profile queries without scopeKey or q
        if profile_id and scope_key is None and not q:
            buckets = self._fetch_attr_totals_conn(
                conn,
                profile_id=profile_id,
                attr_code=attr_code,
                status=status,
                exclude_merged=exclude_merged,
            )
            if buckets is not None:
                return sum(cnt for _, cnt in buckets)

        if q:
            total, _ = self._search_groups_page_conn(
                conn,
                profile_id=profile_id,
                attr_code=attr_code,
                scope_key=scope_key,
                status=status,
                exclude_merged=exclude_merged,
                q=q,
                eff_limit=None,
                eff_offset=0,
                need_page=False,
            )
            return total

        where, params = self._build_group_list_where(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
            query="",
        )
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM pi_attr_groups g {where}", params).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def _search_groups_page_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str | None,
        attr_code: str | None,
        scope_key: str | None,
        status: str | None,
        exclude_merged: bool,
        q: str,
        eff_limit: int | None,
        eff_offset: int,
        need_page: bool = True,
    ) -> tuple[int, list[str]]:
        """Adaptive exact substring search (`LIKE '%q%'`) without any inverted index.

        Preserves exact SQLite LIKE semantics, exact total, and exact sort order across:
        - small filtered subsets (scope_key / small attr_code / pending),
        - zero-hit / low-hit / mid-hit queries (narrow covering scans + PK validation),
        - high-hit queries including single-char hex hits (~199k / 200k) via C-side covering
          COUNT(*) + bidirectional early-stop pagination.
        """
        like = f"%{q}%"
        base_where, base_params = self._build_group_list_where(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
            query="",
        )
        and_or_where = f"{base_where} AND " if base_where else "WHERE "
        pk_pred, pk_params = self._build_pk_group_filter(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
        )
        pk_and = f" AND {pk_pred}" if pk_pred else ""

        def _extra_alias_exists_sql() -> str:
            if self._v4_search_indexes_ready:
                return (
                    "(g.has_extra_alias = 1 AND EXISTS (SELECT 1 FROM pi_attr_aliases a INDEXED BY idx_pi_aliases_group_extra "
                    "WHERE a.group_id = g.id AND a.differs_from_canon = 1 "
                    "AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)))"
                )
            return (
                "EXISTS (SELECT 1 FROM pi_attr_aliases a "
                "WHERE a.group_id = g.id AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?))"
            )

        def _fetch_bidirectional_exists_page(
            *,
            total: int,
            code_first: bool,
            index_hint: str = "",
        ) -> list[str]:
            if not need_page or total <= 0 or eff_offset >= total:
                return []
            if eff_limit is not None:
                take = min(eff_limit, total - eff_offset)
                rev_off = total - eff_offset - take
                use_reverse = rev_off < eff_offset
                scan_off = rev_off if use_reverse else eff_offset
                limit_sql = " LIMIT ? OFFSET ?"
                limit_params: list[Any] = [take, scan_off]
            else:
                use_reverse = False
                limit_sql = ""
                limit_params = []
            direction = "DESC" if use_reverse else "ASC"
            order_sql = f"ORDER BY g.attr_code {direction}, g.scope_key {direction}, g.group_code {direction}, g.id {direction}"
            direct_sql = "(g.group_code LIKE ? OR g.canonical_name LIKE ?)" if code_first else "(g.canonical_name LIKE ? OR g.group_code LIKE ?)"
            alias_sql = _extra_alias_exists_sql()
            rows = conn.execute(
                f"SELECT g.id FROM pi_attr_groups g {index_hint}{and_or_where}({direct_sql} OR {alias_sql}) "
                f"{order_sql}{limit_sql}",
                [*base_params, like, like, like, like, *limit_params],
            ).fetchall()
            page_ids = [str(r[0]) for r in rows]
            if use_reverse:
                page_ids.reverse()
            return page_ids

        # Branch A: cheaply detectable small filtered base (<= 15,000 rows) -> direct C-side EXISTS
        status_not_merged = bool(
            (status and status not in ("all", "merged")) or (not status and exclude_merged)
        )
        small_base_count: int | None = None
        scope_idx_hint = ""
        if profile_id and scope_key is None:
            buckets = self._fetch_attr_totals_conn(
                conn,
                profile_id=profile_id,
                attr_code=attr_code,
                status=status,
                exclude_merged=exclude_merged,
            )
            if buckets is not None:
                tot_base = sum(cnt for _, cnt in buckets)
                if tot_base <= 15000:
                    small_base_count = tot_base
        elif profile_id and scope_key is not None and scope_key != "":
            if status_not_merged and self._v4_search_indexes_ready and (not status or status == "all"):
                scope_idx_hint = "INDEXED BY idx_pi_groups_scope_page_not_merged "
            row_cnt = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM pi_attr_groups g {scope_idx_hint}{base_where}",
                base_params,
            ).fetchone()
            tot_base = int(row_cnt["cnt"]) if row_cnt is not None else 0
            if tot_base <= 15000:
                small_base_count = tot_base

        if small_base_count is not None:
            if small_base_count == 0:
                return 0, []
            is_single_hex_a = len(q) == 1 and q in "0123456789abcdefABCDEF"
            alias_sql_a = _extra_alias_exists_sql()
            row_t = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM pi_attr_groups g {scope_idx_hint}{and_or_where}"
                f"(g.canonical_name LIKE ? OR g.group_code LIKE ? OR {alias_sql_a})",
                [*base_params, like, like, like, like],
            ).fetchone()
            total = int(row_t["cnt"]) if row_t is not None else 0
            page_ids = _fetch_bidirectional_exists_page(
                total=total,
                code_first=is_single_hex_a,
                index_hint=scope_idx_hint,
            )
            return total, page_ids

        # Branch B: large single-profile non-merged DB with V4 covering/partial search indexes
        use_not_merged_idx = bool(
            profile_id
            and scope_key is None
            and status_not_merged
            and self._v4_search_indexes_ready
        )

        if use_not_merged_idx:
            assert profile_id is not None
            raw_cur = conn.cursor()
            raw_cur.row_factory = None
            can_match_hex = all(ch in "0123456789abcdefABCDEF%_" for ch in q)
            is_short_hex = len(q) in (1, 2) and all(ch in "0123456789abcdefABCDEF" for ch in q)
            is_single_hex = len(q) == 1 and is_short_hex
            attr_and = " AND g.attr_code = ?" if attr_code else ""
            extra_status_and = " AND g.status = ?" if (status and status not in ("all", "merged")) else ""
            g_filter_params: list[Any] = [profile_id]
            if attr_code:
                g_filter_params.append(attr_code)
            if status and status not in ("all", "merged"):
                g_filter_params.append(status)

            a_attr_and = " AND attr_code = ?" if attr_code else ""
            a_filter_params: list[Any] = [profile_id]
            if attr_code:
                a_filter_params.append(attr_code)

            direct_cap = 50000 if can_match_hex else 4000
            alias_cap = 20000

            # B1: stream direct group matches up to direct_cap using raw tuples (zero sqlite3.Row GC churn).
            # 1-2 char hex queries match 22%-98.4% of 64-char hex V4 group_codes, so skip B1 straight to B3!
            # For 3+ char hex queries, idx_pi_groups_page_not_merged already yields exact final sort order,
            # eliminating ANY second scan for first/middle/tail pages!
            direct_ids: set[str] = set()
            direct_ordered: list[str] | None = None
            direct_overflow = is_short_hex
            if not direct_overflow:
                if can_match_hex:
                    rows_d = raw_cur.execute(
                        f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_page_not_merged "
                        f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                        f"AND (g.canonical_name LIKE ? OR g.group_code LIKE ?) "
                        f"ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT {direct_cap + 1}",
                        [*g_filter_params, like, like],
                    ).fetchall()
                else:
                    rows_d = raw_cur.execute(
                        f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_search_canon "
                        f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                        f"AND g.canonical_name LIKE ? LIMIT {direct_cap + 1}",
                        [*g_filter_params, like],
                    ).fetchall()
                if len(rows_d) > direct_cap:
                    direct_overflow = True
                elif can_match_hex:
                    direct_ordered = [str(r[0]) for r in rows_d]
                    direct_ids = set(direct_ordered)
                else:
                    direct_ids = {str(r[0]) for r in rows_d}

            if not direct_overflow and not can_match_hex:
                for r in raw_cur.execute(
                    f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_nonhex_code "
                    f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged' "
                    "AND (length(g.group_code) != 64 OR g.group_code GLOB '*[^0-9a-f]*')"
                    f"{extra_status_and} AND g.group_code LIKE ?",
                    [*g_filter_params, like],
                ).fetchall():
                    direct_ids.add(str(r[0]))
                if len(direct_ids) > direct_cap:
                    direct_overflow = True

            # B2: if direct matches stayed under cap, scan ONLY the tiny partial index of non-canonical aliases!
            alias_overflow = False
            if not direct_overflow:
                alias_gids: set[str] = set()
                raw_cur.execute(
                    f"SELECT group_id FROM pi_attr_aliases INDEXED BY idx_pi_aliases_extra_search "
                    f"WHERE profile_id = ?{a_attr_and} AND differs_from_canon = 1 "
                    "AND (raw_alias LIKE ? OR normalized_alias LIKE ?)",
                    [*a_filter_params, like, like],
                )
                while True:
                    batch = raw_cur.fetchmany(4096)
                    if not batch:
                        break
                    for r in batch:
                        alias_gids.add(str(r[0]))
                    if len(alias_gids) > alias_cap:
                        alias_overflow = True
                        break

                if not alias_overflow:
                    extra_alias_ids = alias_gids - direct_ids
                    valid_extra: set[str] = set()
                    if extra_alias_ids:
                        extra_list = list(extra_alias_ids)
                        for off in range(0, len(extra_list), 900):
                            sl = extra_list[off : off + 900]
                            ph = ",".join("?" for _ in sl)
                            for r in raw_cur.execute(
                                f"SELECT g.id FROM pi_attr_groups g WHERE g.id IN ({ph}){pk_and}",
                                [*sl, *pk_params],
                            ).fetchall():
                                valid_extra.add(str(r[0]))
                    matched_ids = direct_ids | valid_extra
                    total = len(matched_ids)
                    if not need_page or total == 0 or eff_offset >= total:
                        raw_cur.close()
                        return total, []
                    if direct_ordered is not None:
                        if not valid_extra:
                            raw_cur.close()
                            sliced_ids = (
                                direct_ordered[eff_offset : eff_offset + eff_limit]
                                if eff_limit is not None
                                else direct_ordered[eff_offset:]
                            )
                            return total, sliced_ids
                        if len(valid_extra) <= 250:
                            # Merge small valid_extra into already-sorted direct_ordered via O(|extra| log N) PK bisect!
                            extra_keys: list[tuple[str, str, str, str]] = []
                            vx_list = list(valid_extra)
                            ph_vx = ",".join("?" for _ in vx_list)
                            for r in raw_cur.execute(
                                f"SELECT attr_code, scope_key, group_code, id FROM pi_attr_groups WHERE id IN ({ph_vx})",
                                vx_list,
                            ).fetchall():
                                extra_keys.append((str(r[0]), str(r[1]), str(r[2]), str(r[3])))
                            extra_keys.sort()
                            key_cache: dict[str, tuple[str, str, str, str]] = {}

                            def _sort_key_of(gid_k: str) -> tuple[str, str, str, str]:
                                cached = key_cache.get(gid_k)
                                if cached is not None:
                                    return cached
                                rk = raw_cur.execute(
                                    "SELECT attr_code, scope_key, group_code, id FROM pi_attr_groups WHERE id = ?",
                                    (gid_k,),
                                ).fetchone()
                                kv = (str(rk[0]), str(rk[1]), str(rk[2]), str(rk[3]))
                                key_cache[gid_k] = kv
                                return kv

                            insertions: list[tuple[int, str]] = []
                            n_dir = len(direct_ordered)
                            prev_lo = 0
                            for ek in extra_keys:
                                lo, hi = prev_lo, n_dir
                                while lo < hi:
                                    mid = (lo + hi) >> 1
                                    if _sort_key_of(direct_ordered[mid]) < ek:
                                        lo = mid + 1
                                    else:
                                        hi = mid
                                insertions.append((lo, ek[3]))
                                prev_lo = lo
                            raw_cur.close()
                            merged_ordered: list[str] = []
                            cur_i = 0
                            for pos_i, egid in insertions:
                                if pos_i > cur_i:
                                    merged_ordered.extend(direct_ordered[cur_i:pos_i])
                                    cur_i = pos_i
                                merged_ordered.append(egid)
                            if cur_i < n_dir:
                                merged_ordered.extend(direct_ordered[cur_i:])
                            sliced_ids = (
                                merged_ordered[eff_offset : eff_offset + eff_limit]
                                if eff_limit is not None
                                else merged_ordered[eff_offset:]
                            )
                            return total, sliced_ids
                    raw_cur.close()
                    if eff_limit is None or total <= 4000:
                        sort_rows: list[tuple[str, str, str, str]] = []
                        m_list = list(matched_ids)
                        scur = conn.cursor()
                        scur.row_factory = None
                        try:
                            for off in range(0, len(m_list), 900):
                                sl = m_list[off : off + 900]
                                ph = ",".join("?" for _ in sl)
                                for r in scur.execute(
                                    f"SELECT attr_code, scope_key, group_code, id FROM pi_attr_groups WHERE id IN ({ph})",
                                    sl,
                                ).fetchall():
                                    sort_rows.append((str(r[0]), str(r[1]), str(r[2]), str(r[3])))
                        finally:
                            scur.close()
                        sort_rows.sort()
                        sliced = (
                            sort_rows[eff_offset : eff_offset + eff_limit]
                            if eff_limit is not None
                            else sort_rows[eff_offset:]
                        )
                        return total, [t[3] for t in sliced]
                    # 2k < total <= 35k: bidirectional early-stop scan over covering sort index (zero PK sort!)
                    take = min(eff_limit, total - eff_offset)
                    rev_off = total - eff_offset - take
                    use_reverse = rev_off < eff_offset
                    scan_off = rev_off if use_reverse else eff_offset
                    direction = "DESC" if use_reverse else "ASC"
                    target_end = scan_off + take
                    page_ids: list[str] = []
                    seen_matches = 0
                    cur_p = conn.cursor()
                    cur_p.row_factory = None
                    try:
                        cur_p.execute(
                            f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_page_not_merged "
                            f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                            f"ORDER BY g.attr_code {direction}, g.scope_key {direction}, g.group_code {direction}, g.id {direction}",
                            g_filter_params,
                        )
                        while seen_matches < target_end:
                            batch = cur_p.fetchmany(2048)
                            if not batch:
                                break
                            for r in batch:
                                gid = str(r[0])
                                if gid in matched_ids:
                                    if seen_matches >= scan_off:
                                        page_ids.append(gid)
                                    seen_matches += 1
                                    if seen_matches >= target_end:
                                        break
                    finally:
                        cur_p.close()
                    if use_reverse:
                        page_ids.reverse()
                    return total, page_ids

            # B3: High-hit C-side per-attr_code covering COUNT(*) (ZERO temp B-tree because leading index cols
            # are `(profile_id, attr_code)`) + covering attr-bucket jump bidirectional early-stop page fetch!
            # Probe the tiny non-canonical alias partial index first: when sparse (<= 1,500), skip EXISTS entirely!
            sparse_extra_alias_ids: set[str] | None = None
            if direct_overflow and not is_single_hex:
                a_probe = raw_cur.execute(
                    f"SELECT group_id FROM pi_attr_aliases INDEXED BY idx_pi_aliases_extra_search "
                    f"WHERE profile_id = ?{a_attr_and} AND differs_from_canon = 1 "
                    "AND (raw_alias LIKE ? OR normalized_alias LIKE ?) LIMIT 1501",
                    [*a_filter_params, like, like],
                ).fetchall()
                if len(a_probe) <= 1500:
                    sparse_extra_alias_ids = {str(r[0]) for r in a_probe}

            direct_pred_hex = "(g.group_code LIKE ? OR g.canonical_name LIKE ?)" if is_single_hex else "(g.canonical_name LIKE ? OR g.group_code LIKE ?)"
            alias_exists_extra = (
                "(g.has_extra_alias = 1 AND EXISTS (SELECT 1 FROM pi_attr_aliases a INDEXED BY idx_pi_aliases_group_extra "
                "WHERE a.group_id = g.id AND a.differs_from_canon = 1 "
                "AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)))"
            )

            bucket_counts: dict[str, int] = {}
            if sparse_extra_alias_ids is not None:
                if can_match_hex:
                    main_rows = raw_cur.execute(
                        f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g INDEXED BY idx_pi_groups_page_not_merged "
                        f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                        f"AND {direct_pred_hex} "
                        "GROUP BY g.attr_code ORDER BY g.attr_code ASC",
                        [*g_filter_params, like, like],
                    ).fetchall()
                else:
                    main_rows = raw_cur.execute(
                        f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g INDEXED BY idx_pi_groups_search_canon "
                        f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                        "AND g.canonical_name LIKE ? "
                        "GROUP BY g.attr_code ORDER BY g.attr_code ASC",
                        [*g_filter_params, like],
                    ).fetchall()
            elif can_match_hex:
                main_rows = raw_cur.execute(
                    f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g INDEXED BY idx_pi_groups_page_not_merged "
                    f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                    f"AND ({direct_pred_hex} OR {alias_exists_extra}) "
                    "GROUP BY g.attr_code ORDER BY g.attr_code ASC",
                    [*g_filter_params, like, like, like, like],
                ).fetchall()
            else:
                main_rows = raw_cur.execute(
                    f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g INDEXED BY idx_pi_groups_search_canon "
                    f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged'{extra_status_and} "
                    f"AND (g.canonical_name LIKE ? OR {alias_exists_extra}) "
                    "GROUP BY g.attr_code ORDER BY g.attr_code ASC",
                    [*g_filter_params, like, like, like],
                ).fetchall()
            for r in main_rows:
                cnt_r = int(r[1])
                if cnt_r > 0:
                    bucket_counts[str(r[0])] = cnt_r

            extra_cand_ids: set[str] = set()
            if sparse_extra_alias_ids:
                extra_cand_ids.update(sparse_extra_alias_ids)
            if not can_match_hex:
                for r in raw_cur.execute(
                    f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_nonhex_code "
                    f"WHERE g.profile_id = ?{attr_and} AND g.status != 'merged' "
                    "AND (length(g.group_code) != 64 OR g.group_code GLOB '*[^0-9a-f]*')"
                    f"{extra_status_and} AND g.group_code LIKE ?",
                    [*g_filter_params, like],
                ).fetchall():
                    extra_cand_ids.add(str(r[0]))

            if extra_cand_ids:
                ex_list = list(extra_cand_ids)
                for off in range(0, len(ex_list), 900):
                    sl = ex_list[off : off + 900]
                    ph = ",".join("?" for _ in sl)
                    if sparse_extra_alias_ids is not None:
                        if can_match_hex:
                            ex_rows = raw_cur.execute(
                                f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g WHERE g.id IN ({ph}){pk_and} "
                                "AND NOT (g.canonical_name LIKE ? OR g.group_code LIKE ?) GROUP BY g.attr_code",
                                [*sl, *pk_params, like, like],
                            ).fetchall()
                        else:
                            ex_rows = raw_cur.execute(
                                f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g WHERE g.id IN ({ph}){pk_and} "
                                "AND NOT (g.canonical_name LIKE ?) GROUP BY g.attr_code",
                                [*sl, *pk_params, like],
                            ).fetchall()
                    else:
                        ex_rows = raw_cur.execute(
                            f"SELECT g.attr_code, COUNT(*) FROM pi_attr_groups g WHERE g.id IN ({ph}){pk_and} "
                            f"AND NOT (g.canonical_name LIKE ? OR {alias_exists_extra}) GROUP BY g.attr_code",
                            [*sl, *pk_params, like, like, like],
                        ).fetchall()
                    for r in ex_rows:
                        ac_r = str(r[0])
                        bucket_counts[ac_r] = bucket_counts.get(ac_r, 0) + int(r[1])

            sorted_buckets = sorted((ac, cnt) for ac, cnt in bucket_counts.items() if cnt > 0)
            total = sum(cnt for _, cnt in sorted_buckets)
            if not need_page or total == 0 or eff_offset >= total:
                raw_cur.close()
                return total, []

            # Jump directly to overlapping attr_code bucket(s) and run 100% COVERING bidirectional scan!
            take_total = min(eff_limit, total - eff_offset) if eff_limit is not None else (total - eff_offset)
            page_direct_sql = (
                "(g.group_code LIKE ? OR g.canonical_name LIKE ?)"
                if is_single_hex
                else "(g.canonical_name LIKE ? OR g.group_code LIKE ?)"
            )
            no_extra_alias_hits = sparse_extra_alias_ids is not None and len(sparse_extra_alias_ids) == 0
            if no_extra_alias_hits:
                page_pred_sql = page_direct_sql
                q_params = [like, like]
            else:
                page_pred_sql = f"({page_direct_sql} OR {alias_exists_extra})"
                q_params = [like, like, like, like]

            page_ids = []
            cum = 0
            try:
                for b_attr, b_cnt in sorted_buckets:
                    b_end = cum + b_cnt
                    if b_end <= eff_offset:
                        cum = b_end
                        continue
                    if len(page_ids) >= take_total:
                        break
                    local_off = max(0, eff_offset - cum)
                    local_take = min(b_cnt - local_off, take_total - len(page_ids))
                    rev_off = b_cnt - local_off - local_take
                    use_reverse = rev_off < local_off
                    scan_off = rev_off if use_reverse else local_off
                    direction = "DESC" if use_reverse else "ASC"
                    b_params: list[Any] = [profile_id, b_attr]
                    if status and status not in ("all", "merged"):
                        b_params.append(status)
                    b_rows = raw_cur.execute(
                        f"SELECT g.id FROM pi_attr_groups g INDEXED BY idx_pi_groups_page_not_merged "
                        f"WHERE g.profile_id = ? AND g.attr_code = ? AND g.status != 'merged'{extra_status_and} "
                        f"AND {page_pred_sql} "
                        f"ORDER BY g.attr_code {direction}, g.scope_key {direction}, g.group_code {direction}, g.id {direction} "
                        "LIMIT ? OFFSET ?",
                        [*b_params, *q_params, local_take, scan_off],
                    ).fetchall()
                    b_ids = [str(r[0]) for r in b_rows]
                    if use_reverse:
                        b_ids.reverse()
                    page_ids.extend(b_ids)
                    cum = b_end
            finally:
                raw_cur.close()
            return total, page_ids

        # Branch C: general fallback (profile_id=None, status='merged', exclude_merged=False, or large scope_key='')
        is_single_hex_c = len(q) == 1 and q in "0123456789abcdefABCDEF"
        alias_sql_c = _extra_alias_exists_sql()
        row_c = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM pi_attr_groups g {and_or_where}"
            f"(g.canonical_name LIKE ? OR g.group_code LIKE ? OR {alias_sql_c})",
            [*base_params, like, like, like, like],
        ).fetchone()
        total = int(row_c["cnt"]) if row_c is not None else 0
        page_ids = _fetch_bidirectional_exists_page(
            total=total,
            code_first=is_single_hex_c,
        )
        return total, page_ids

    def _find_query_matched_group_ids_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str | None,
        attr_code: str | None,
        scope_key: str | None,
        status: str | None,
        exclude_merged: bool,
        q: str,
    ) -> set[str]:
        """Find exact set of group IDs matching substring `q` using covering scans."""
        like = f"%{q}%"
        base_where, base_params = self._build_group_list_where(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
            query="",
        )
        and_or_where = f"{base_where} AND " if base_where else "WHERE "
        direct_and_or_where = and_or_where
        if status and status not in ("all", "merged") and scope_key is None:
            direct_and_or_where = f"{and_or_where}g.status != 'merged' AND "

        direct_ids: set[str] = {
            str(r[0])
            for r in conn.execute(
                f"SELECT g.id FROM pi_attr_groups g {direct_and_or_where}(g.canonical_name LIKE ? OR g.group_code LIKE ?)",
                [*base_params, like, like],
            ).fetchall()
        }

        a_clauses: list[str] = []
        a_params: list[Any] = []
        if profile_id:
            a_clauses.append("profile_id = ?")
            a_params.append(profile_id)
        if attr_code:
            a_clauses.append("attr_code = ?")
            a_params.append(attr_code)
        a_clauses.append("(raw_alias LIKE ? OR normalized_alias LIKE ?)")
        a_params.extend((like, like))
        alias_gids: set[str] = {
            str(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT group_id FROM pi_attr_aliases WHERE {' AND '.join(a_clauses)}",
                a_params,
            ).fetchall()
        }

        extra_alias_ids = alias_gids - direct_ids
        if not extra_alias_ids:
            return direct_ids

        pk_pred, pk_params = self._build_pk_group_filter(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
        )
        pk_and = f" AND {pk_pred}" if pk_pred else ""
        valid_extra: set[str] = set()
        extra_list = list(extra_alias_ids)
        for off in range(0, len(extra_list), 900):
            sl = extra_list[off : off + 900]
            ph = ",".join("?" for _ in sl)
            for r in conn.execute(
                f"SELECT g.id FROM pi_attr_groups g WHERE g.id IN ({ph}){pk_and}",
                [*sl, *pk_params],
            ).fetchall():
                valid_extra.add(str(r[0]))
        return direct_ids | valid_extra

    def _hydrate_group_page_conn(
        self,
        conn: sqlite3.Connection,
        page_ids: list[str],
        *,
        profile_id: str | None,
        include_aliases: bool,
        include_embeddings: bool,
    ) -> list[dict[str, Any]]:
        """Hydrate full group objects + ordered aliases for the exact page IDs in one read snapshot."""
        if not page_ids:
            return []

        # Determine which profiles are V4 (read materialized hit_count directly, zero COUNT(DISTINCT)!)
        v4_profile_ids: set[str] = set()
        if profile_id:
            prow = conn.execute(
                "SELECT active_release_id FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if prow is not None and prow["active_release_id"]:
                v4_profile_ids.add(profile_id)
        else:
            for prow in conn.execute(
                "SELECT id FROM pi_profiles WHERE active_release_id IS NOT NULL AND active_release_id != ''"
            ).fetchall():
                v4_profile_ids.add(str(prow["id"]))

        emb_col = "embedding_json" if include_embeddings else "(embedding_json IS NOT NULL AND embedding_json != '') AS has_embedding"
        row_by_id: dict[str, sqlite3.Row] = {}
        for idx in range(0, len(page_ids), 400):
            chunk = page_ids[idx : idx + 400]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"""
                SELECT id, profile_id, attr_code, scope_key, group_code, canonical_name,
                       status, target_concept_id, merged_into_group_id, {emb_col},
                       hit_count, (natural_key_json IS NOT NULL) AS has_natural_key,
                       version, created_at, updated_at
                FROM pi_attr_groups
                WHERE id IN ({ph})
                """,
                chunk,
            ).fetchall():
                row_by_id[str(r["id"])] = r

        ordered_rows = [row_by_id[gid] for gid in page_ids if gid in row_by_id]
        if not ordered_rows:
            return []

        gids = [str(r["id"]) for r in ordered_rows]

        # Bulk-resolve merged target group codes (only if any row on page is merged)
        merged_target_ids = sorted({str(r["merged_into_group_id"]) for r in ordered_rows if r["merged_into_group_id"]})
        merged_code_map: dict[str, str | None] = {}
        if merged_target_ids:
            for mid in merged_target_ids:
                t_row = self._resolve_group_row_conn(conn, mid)
                merged_code_map[mid] = str(t_row["group_code"]) if t_row is not None else None

        aliases_by_gid: dict[str, list[dict[str, Any]]] = {gid: [] for gid in gids}
        obs_counts_by_gid: dict[str, int] = {}
        if include_aliases:
            legacy_gids = [
                str(r["id"])
                for r in ordered_rows
                if not r["has_natural_key"] and str(r["profile_id"]) not in v4_profile_ids
            ]
            for idx in range(0, len(gids), 400):
                chunk = gids[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                # Uses idx_pi_aliases_group_order (group_id, hit_count DESC, created_at ASC, id ASC) with ZERO temp sort!
                a_rows = conn.execute(
                    f"""
                    SELECT id, group_id, raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    FROM pi_attr_aliases
                    WHERE group_id IN ({ph})
                    ORDER BY group_id ASC, hit_count DESC, created_at ASC, id ASC
                    """,
                    chunk,
                ).fetchall()
                for ar in a_rows:
                    hc = ar[5]
                    aliases_by_gid[str(ar[1])].append(
                        {
                            "id": ar[0],
                            "groupId": ar[1],
                            "rawAlias": ar[2],
                            "normalizedAlias": ar[3],
                            "source": ar[4],
                            "hitCount": int(hc if hc is not None else 1),
                            "lastHitAt": ar[6],
                            "createdAt": ar[7],
                        }
                    )

            # Legacy V3 fallback ONLY for non-V4 rows — V4 rows NEVER run COUNT(DISTINCT)!
            if legacy_gids:
                for idx in range(0, len(legacy_gids), 400):
                    lchunk = legacy_gids[idx : idx + 400]
                    ph_l = ",".join("?" for _ in lchunk)
                    o_rows = conn.execute(
                        f"""
                        SELECT a.group_id, COUNT(DISTINCT o.item_key) AS cnt
                        FROM pi_item_observations o
                        JOIN pi_attr_aliases a ON a.id = o.alias_id
                        WHERE a.group_id IN ({ph_l})
                        GROUP BY a.group_id
                        """,
                        lchunk,
                    ).fetchall()
                    for orow in o_rows:
                        obs_counts_by_gid[str(orow[0])] = int(orow[1] or 0)

        out: list[dict[str, Any]] = []
        for row in ordered_rows:
            gid = str(row["id"])
            merged_id = row["merged_into_group_id"]
            has_emb = bool(row["embedding_json"]) if include_embeddings else bool(row["has_embedding"])
            item: dict[str, Any] = {
                "id": gid,
                "profileId": row["profile_id"],
                "attrCode": row["attr_code"],
                "scopeKey": row["scope_key"],
                "groupCode": row["group_code"],
                "canonicalName": row["canonical_name"],
                "isProfileConcept": str(row["target_concept_id"] or "").startswith("pconcept_"),
                "status": row["status"],
                "mergedIntoGroupId": merged_id,
                "mergedIntoGroupCode": merged_code_map.get(str(merged_id)) if merged_id else None,
                "version": int(row["version"]),
                "hasEmbedding": has_emb,
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            if include_aliases:
                aliases = aliases_by_gid.get(gid) or []
                item["aliases"] = aliases
                if row["has_natural_key"] or str(row["profile_id"]) in v4_profile_ids:
                    item["hitCount"] = int(row["hit_count"] or 0)
                else:
                    obs_cnt = obs_counts_by_gid.get(gid, 0)
                    item["hitCount"] = obs_cnt if obs_cnt > 0 else sum(int(a.get("hitCount") or 0) for a in aliases)
            if include_embeddings:
                item["embedding"] = _json_loads(row["embedding_json"], None)
            out.append(item)
        return out

    def list_groups_page(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
        include_aliases: bool = True,
        include_embeddings: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Single-connection, single read-only transaction pagination returning `{groups, total, limit, offset}`."""
        eff_limit = int(limit) if (limit is not None and int(limit) > 0) else None
        eff_offset = max(0, int(offset))
        q = query.strip()

        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                self._check_profile_maintenance_conn(conn, profile_id)
                if q:
                    total, page_ids = self._search_groups_page_conn(
                        conn,
                        profile_id=profile_id,
                        attr_code=attr_code,
                        scope_key=scope_key,
                        status=status,
                        exclude_merged=exclude_merged,
                        q=q,
                        eff_limit=eff_limit,
                        eff_offset=eff_offset,
                        need_page=True,
                    )
                elif eff_limit is None:
                    where, params = self._build_group_list_where(
                        profile_id=profile_id,
                        attr_code=attr_code,
                        scope_key=scope_key,
                        status=status,
                        exclude_merged=exclude_merged,
                        query="",
                    )
                    id_rows = conn.execute(
                        f"SELECT g.id FROM pi_attr_groups g {where} "
                        "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC",
                        params,
                    ).fetchall()
                    page_ids = [str(r[0]) for r in id_rows]
                    total = len(page_ids)
                else:
                    attr_buckets = (
                        self._fetch_attr_totals_conn(
                            conn,
                            profile_id=profile_id,
                            attr_code=attr_code,
                            status=status,
                            exclude_merged=exclude_merged,
                        )
                        if (profile_id and scope_key is None)
                        else None
                    )
                    if attr_buckets is not None:
                        total = sum(cnt for _, cnt in attr_buckets)
                        if total == 0 or eff_offset >= total:
                            page_ids = []
                        elif total <= 4000:
                            where, params = self._build_group_list_where(
                                profile_id=profile_id,
                                attr_code=attr_code,
                                scope_key=scope_key,
                                status=status,
                                exclude_merged=exclude_merged,
                                query="",
                            )
                            id_rows = conn.execute(
                                f"SELECT g.id FROM pi_attr_groups g {where} "
                                "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC LIMIT ? OFFSET ?",
                                [*params, eff_limit, eff_offset],
                            ).fetchall()
                            page_ids = [str(r[0]) for r in id_rows]
                        else:
                            # Attr-bucket jump + bidirectional covering index scan:
                            # jumps straight to overlapping attr_code bucket(s) and scans from the closer end!
                            take_total = min(eff_limit, total - eff_offset)
                            page_ids = []
                            cum = 0
                            for b_attr, b_cnt in attr_buckets:
                                b_end = cum + b_cnt
                                if b_end <= eff_offset:
                                    cum = b_end
                                    continue
                                if len(page_ids) >= take_total:
                                    break
                                local_off = max(0, eff_offset - cum)
                                local_take = min(b_cnt - local_off, take_total - len(page_ids))
                                rev_off = b_cnt - local_off - local_take
                                b_where, b_params = self._build_group_list_where(
                                    profile_id=profile_id,
                                    attr_code=b_attr,
                                    scope_key=None,
                                    status=status,
                                    exclude_merged=exclude_merged,
                                    query="",
                                )
                                if rev_off < local_off:
                                    b_rows = conn.execute(
                                        f"SELECT g.id FROM pi_attr_groups g {b_where} "
                                        "ORDER BY g.attr_code DESC, g.scope_key DESC, g.group_code DESC, g.id DESC "
                                        "LIMIT ? OFFSET ?",
                                        [*b_params, local_take, rev_off],
                                    ).fetchall()
                                    b_ids = [str(r[0]) for r in b_rows]
                                    b_ids.reverse()
                                else:
                                    b_rows = conn.execute(
                                        f"SELECT g.id FROM pi_attr_groups g {b_where} "
                                        "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC "
                                        "LIMIT ? OFFSET ?",
                                        [*b_params, local_take, local_off],
                                    ).fetchall()
                                    b_ids = [str(r[0]) for r in b_rows]
                                page_ids.extend(b_ids)
                                cum = b_end
                    else:
                        total = self._count_groups_conn(
                            conn,
                            profile_id=profile_id,
                            attr_code=attr_code,
                            scope_key=scope_key,
                            status=status,
                            exclude_merged=exclude_merged,
                            query="",
                        )
                        if total == 0 or eff_offset >= total:
                            page_ids = []
                        else:
                            where, params = self._build_group_list_where(
                                profile_id=profile_id,
                                attr_code=attr_code,
                                scope_key=scope_key,
                                status=status,
                                exclude_merged=exclude_merged,
                                query="",
                            )
                            take = min(eff_limit, total - eff_offset)
                            rev_off = total - eff_offset - take
                            if eff_offset > 2000 and rev_off < eff_offset:
                                id_rows = conn.execute(
                                    f"SELECT g.id FROM pi_attr_groups g {where} "
                                    "ORDER BY g.attr_code DESC, g.scope_key DESC, g.group_code DESC, g.id DESC "
                                    "LIMIT ? OFFSET ?",
                                    [*params, take, rev_off],
                                ).fetchall()
                                page_ids = [str(r[0]) for r in id_rows]
                                page_ids.reverse()
                            else:
                                id_rows = conn.execute(
                                    f"SELECT g.id FROM pi_attr_groups g {where} "
                                    "ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC, g.id ASC "
                                    "LIMIT ? OFFSET ?",
                                    [*params, eff_limit, eff_offset],
                                ).fetchall()
                                page_ids = [str(r[0]) for r in id_rows]

                groups = self._hydrate_group_page_conn(
                    conn,
                    page_ids,
                    profile_id=profile_id,
                    include_aliases=include_aliases,
                    include_embeddings=include_embeddings,
                )
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

        return {"groups": groups, "total": total, "limit": limit, "offset": offset}

    def list_groups_page_json(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
        include_aliases: bool = True,
        include_embeddings: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> bytes:
        """Single-connection, single-transaction pagination serialized ONCE directly to UTF-8 JSON bytes."""
        payload = self.list_groups_page(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
            query=query,
            include_aliases=include_aliases,
            include_embeddings=include_embeddings,
            limit=limit,
            offset=offset,
        )
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def count_groups_by_attr(
        self,
        *,
        profile_id: str,
        status: str | None = None,
        exclude_merged: bool = False,
    ) -> dict[str, int]:
        """Fast read-only per-attribute group counts (O(1) via pi_v4_group_totals, index fallback otherwise)."""
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                self._check_profile_maintenance_conn(conn, profile_id)
                buckets = self._fetch_attr_totals_conn(
                    conn,
                    profile_id=profile_id,
                    attr_code=None,
                    status=status,
                    exclude_merged=exclude_merged,
                )
                if buckets is not None:
                    return {attr: cnt for attr, cnt in buckets}
                clauses = ["profile_id = ?"]
                params: list[Any] = [profile_id]
                if status and status != "all":
                    clauses.append("status = ?")
                    params.append(status)
                elif exclude_merged:
                    clauses.append("status != 'merged'")
                rows = conn.execute(
                    f"SELECT attr_code, COUNT(*) AS cnt FROM pi_attr_groups "
                    f"WHERE {' AND '.join(clauses)} GROUP BY attr_code ORDER BY attr_code ASC",
                    params,
                ).fetchall()
                return {str(r[0]): int(r[1]) for r in rows if int(r[1]) > 0}
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    def count_groups(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
    ) -> int:
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                return self._count_groups_conn(
                    conn,
                    profile_id=profile_id,
                    attr_code=attr_code,
                    scope_key=scope_key,
                    status=status,
                    exclude_merged=exclude_merged,
                    query=query,
                )
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    def list_groups(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        exclude_merged: bool = False,
        query: str = "",
        include_aliases: bool = True,
        include_embeddings: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        page = self.list_groups_page(
            profile_id=profile_id,
            attr_code=attr_code,
            scope_key=scope_key,
            status=status,
            exclude_merged=exclude_merged,
            query=query,
            include_aliases=include_aliases,
            include_embeddings=include_embeddings,
            limit=limit,
            offset=offset,
        )
        return page["groups"]

    def create_group(
        self,
        *,
        profile_id: str,
        attr_code: str,
        canonical_name: str,
        scope_key: str = "",
        group_code: str | None = None,
        status: str = "active",
        aliases: list[str] | None = None,
        alias_source: str = "manual",
    ) -> dict[str, Any]:
        clean_name = canonical_name.strip()
        if not clean_name:
            raise ValueError("canonicalName cannot be empty.")
        now = utc_now_iso()
        gid = f"grp_{uuid.uuid4().hex[:10]}"
        with self._lock, closing(self._connect()) as conn, conn:
            self._check_profile_maintenance_conn(conn, profile_id)
            code = (group_code or "").strip() or self._generate_group_code(conn, profile_id, attr_code, scope_key)
            conn.execute(
                """
                INSERT INTO pi_attr_groups (
                    id, profile_id, attr_code, scope_key, group_code, canonical_name,
                    status, merged_into_group_id, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                """,
                (gid, profile_id, attr_code, scope_key, code, clean_name, status, now, now),
            )
            self._adjust_v4_group_total_if_seeded_conn(
                conn,
                profile_id=profile_id,
                attr_code=attr_code,
                status=status,
                delta=1,
                now=now,
            )
            all_aliases = [clean_name, *(aliases or [])]
            for raw_alias in all_aliases:
                raw_clean = str(raw_alias or "").strip()
                norm = normalize_alias_key(raw_clean)
                if not norm:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, raw_clean, norm, alias_source, now, now),
                )
            row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (gid,)).fetchone()
            result = self._row_to_group(conn, row, include_aliases=True)
        self._notify("group_created", gid, {"profileId": profile_id, "attrCode": attr_code})
        return result

    def create_group_for_value_atomic(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        raw_value: str,
        normalized_alias: str,
        canonical_name: str | None = None,
        status: str = "active",
        alias_source: str = "auto_new",
    ) -> tuple[dict[str, Any], bool]:
        """Transactionally create a new group+alias or return existing group if alias raced.

        Returns `(group_dict, created_bool)`.
        """
        canon = (canonical_name or raw_value).strip()
        norm = normalized_alias or normalize_alias_key(raw_value)
        canon_norm = normalize_alias_key(canon)
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_alias = conn.execute(
                    """
                    SELECT id, group_id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, attr_code, scope_key, norm),
                ).fetchone()
                if existing_alias is not None:
                    conn.execute(
                        "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                        (now, existing_alias["id"]),
                    )
                    resolved = self._resolve_group_row_conn(conn, existing_alias["group_id"])
                    conn.execute("COMMIT")
                    if resolved is not None:
                        return self._row_to_group(conn, resolved, include_aliases=False), False

                # Also check canonical_name alias key so concurrent inserts with distinct raw aliases
                # for the same canonical_name converge onto one group instead of creating duplicates.
                if canon_norm and canon_norm != norm:
                    existing_canon = conn.execute(
                        """
                        SELECT id, group_id FROM pi_attr_aliases
                        WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                        """,
                        (profile_id, attr_code, scope_key, canon_norm),
                    ).fetchone()
                    if existing_canon is not None:
                        resolved = self._resolve_group_row_conn(conn, existing_canon["group_id"])
                        if resolved is not None:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO pi_attr_aliases (
                                    id, profile_id, attr_code, scope_key, group_id,
                                    raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                                """,
                                (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, resolved["id"], raw_value.strip(), norm, alias_source, now, now),
                            )
                            conn.execute(
                                "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                                (now, existing_canon["id"]),
                            )
                            conn.execute("COMMIT")
                            return self._row_to_group(conn, resolved, include_aliases=False), False

                gid = f"grp_{uuid.uuid4().hex[:10]}"
                code = self._generate_group_code(conn, profile_id, attr_code, scope_key)
                conn.execute(
                    """
                    INSERT INTO pi_attr_groups (
                        id, profile_id, attr_code, scope_key, group_code, canonical_name,
                        status, merged_into_group_id, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                    """,
                    (gid, profile_id, attr_code, scope_key, code, canon, status, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, raw_value.strip(), norm, alias_source, now, now),
                )
                if canon_norm and canon_norm != norm:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, canon, canon_norm, alias_source, now, now),
                    )
                row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (gid,)).fetchone()
                conn.execute("COMMIT")
                result = self._row_to_group(conn, row, include_aliases=False)
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                # Concurrent insert won the unique alias race -> fetch winner & increment hit
                conn.execute("BEGIN IMMEDIATE")
                winner = conn.execute(
                    """
                    SELECT id, group_id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, attr_code, scope_key, norm),
                ).fetchone()
                if winner is None:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute(
                    "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                    (now, winner["id"]),
                )
                resolved = self._resolve_group_row_conn(conn, winner["group_id"])
                conn.execute("COMMIT")
                assert resolved is not None
                return self._row_to_group(conn, resolved, include_aliases=False), False
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self._notify("group_created", result["id"], {"profileId": profile_id, "attrCode": attr_code})
        return result, True

    def lookup_alias(
        self,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        normalized_alias: str,
        *,
        record_hit: bool = True,
    ) -> dict[str, Any] | None:
        if not normalized_alias:
            return None
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT id, group_id FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, attr_code, scope_key, normalized_alias),
            ).fetchone()
            if row is None:
                return None
            if record_hit:
                conn.execute(
                    "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
            resolved = self._resolve_group_row_conn(conn, row["group_id"])
            return self._row_to_group(conn, resolved, include_aliases=False) if resolved else None

    def upsert_alias_and_hit(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        group_id: str,
        raw_alias: str,
        source: str = "auto_llm",
        create_if_missing: bool = True,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically insert an alias (hit_count=1) or increment hit_count if already on this group.

        Returns `(alias_dict_or_none, newly_created_bool)`.
        Never steals an alias already owned by a different active group.
        """
        clean = str(raw_alias or "").strip()
        norm = normalize_alias_key(clean)
        if not norm:
            return None, False
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            target = self._resolve_group_row_conn(conn, group_id)
            if target is None:
                return None, False
            target_id = str(target["id"])
            existing = conn.execute(
                """
                SELECT * FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, attr_code, scope_key, norm),
            ).fetchone()
            if existing is not None:
                existing_resolved = self._resolve_group_row_conn(conn, existing["group_id"])
                if existing_resolved is not None and str(existing_resolved["id"]) == target_id:
                    conn.execute(
                        "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                        (now, existing["id"]),
                    )
                    updated = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (existing["id"],)).fetchone()
                    return (self._row_to_alias(updated) if updated is not None else None), False
                return None, False

            if not create_if_missing:
                return None, False

            aid = f"als_{uuid.uuid4().hex[:10]}"
            try:
                conn.execute(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (aid, profile_id, attr_code, scope_key, target_id, clean, norm, source, now, now),
                )
            except sqlite3.IntegrityError:
                row = conn.execute(
                    """
                    SELECT * FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, attr_code, scope_key, norm),
                ).fetchone()
                if row is not None and str(row["group_id"]) == target_id:
                    conn.execute(
                        "UPDATE pi_attr_aliases SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    updated = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (row["id"],)).fetchone()
                    return (self._row_to_alias(updated) if updated is not None else None), False
                return None, False

            created = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (aid,)).fetchone()
            alias_out = self._row_to_alias(created) if created is not None else None
        if alias_out is not None:
            self._notify("alias_added", alias_out["id"], {"groupId": target_id, "source": source})
        return alias_out, True

    def promote_alias_to_canonical(self, group_id: str, alias_id: str) -> dict[str, Any]:
        """Promote an alias to be the group's canonicalName while preserving old canonical & group_id."""
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            grp = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (group_id,)).fetchone()
            if grp is None:
                raise KeyError(f"Group not found: {group_id}")
            self._check_profile_maintenance_conn(conn, str(grp["profile_id"]))
            if grp["status"] == "merged":
                raise ValueError("已合并重定向的属性组不可切换标准词。")

            alias = conn.execute(
                "SELECT * FROM pi_attr_aliases WHERE id = ? AND group_id = ?",
                (alias_id, group_id),
            ).fetchone()
            if alias is None:
                raise KeyError(f"Alias not found in group {group_id}: {alias_id}")

            old_canonical = str(grp["canonical_name"] or "").strip()
            old_norm = normalize_alias_key(old_canonical)
            if old_norm:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 1, ?, ?)
                    """,
                    (
                        f"als_{uuid.uuid4().hex[:10]}",
                        grp["profile_id"],
                        grp["attr_code"],
                        grp["scope_key"],
                        group_id,
                        old_canonical,
                        old_norm,
                        now,
                        now,
                    ),
                )

            new_canonical = str(alias["raw_alias"] or "").strip()
            if not new_canonical:
                raise ValueError("目标别名为空，无法设为标准词。")

            conn.execute(
                """
                UPDATE pi_attr_groups
                SET canonical_name = ?, embedding_json = NULL, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (new_canonical, now, group_id),
            )
            updated = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (group_id,)).fetchone()
            result = self._row_to_group(conn, updated, include_aliases=True)
        self._notify("group_alias_promoted", group_id, {"aliasId": alias_id, "canonicalName": new_canonical})
        return result

    def lookup_value_cache(
        self,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        normalized_value: str,
    ) -> dict[str, Any] | None:
        if not normalized_value:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT group_id FROM pi_value_cache
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_value = ?
                """,
                (profile_id, attr_code, scope_key, normalized_value),
            ).fetchone()
            if row is None:
                return None
            resolved = self._resolve_group_row_conn(conn, row["group_id"])
            return self._row_to_group(conn, resolved, include_aliases=False) if resolved else None

    def save_value_cache(
        self,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        normalized_value: str,
        group_id: str,
        source_path: str,
    ) -> None:
        if not normalized_value:
            return
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_value_cache (
                    id, profile_id, attr_code, scope_key, normalized_value, group_id,
                    source_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, attr_code, scope_key, normalized_value)
                DO UPDATE SET group_id = excluded.group_id, source_path = excluded.source_path, updated_at = excluded.updated_at
                """,
                (f"vc_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, normalized_value, group_id, source_path, now, now),
            )

    def search_aliases_text(
        self,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        query_terms: list[str],
        limit: int = 30,
    ) -> list[str]:
        """Full alias text search returning candidate group_ids."""
        terms = [t for t in query_terms if t]
        if not terms:
            return []
        with self._lock, closing(self._connect()) as conn:
            found_ids: list[str] = []
            seen: set[str] = set()
            for term in terms[:8]:
                like = f"%{term}%"
                rows = conn.execute(
                    """
                    SELECT DISTINCT a.group_id
                    FROM pi_attr_aliases a
                    JOIN pi_attr_groups g ON g.id = a.group_id
                    WHERE a.profile_id = ? AND a.attr_code = ? AND a.scope_key = ?
                      AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ? OR g.canonical_name LIKE ?)
                    LIMIT ?
                    """,
                    (profile_id, attr_code, scope_key, like, like, like, limit),
                ).fetchall()
                for r in rows:
                    resolved = self._resolve_group_row_conn(conn, r["group_id"])
                    if resolved is not None and resolved["status"] != "merged" and resolved["id"] not in seen:
                        seen.add(resolved["id"])
                        found_ids.append(resolved["id"])
                        if len(found_ids) >= limit:
                            return found_ids
            return found_ids

    def save_group_embedding(self, group_id: str, vector: list[float]) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE pi_attr_groups SET embedding_json = ? WHERE id = ?",
                (_json_dumps(vector), group_id),
            )

    def update_group(
        self,
        group_id: str,
        *,
        canonical_name: str | None = None,
        group_code: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (group_id,)).fetchone()
            if row is None:
                raise KeyError(f"Group not found: {group_id}")
            self._check_profile_maintenance_conn(conn, str(row["profile_id"]))
            next_name = canonical_name.strip() if canonical_name is not None else row["canonical_name"]
            if not next_name:
                raise ValueError("canonicalName cannot be empty.")
            next_code = group_code.strip() if group_code is not None else row["group_code"]
            next_status = status if status is not None else row["status"]
            # Clear cached embedding if canonical name changed
            next_emb = None if canonical_name is not None and next_name != row["canonical_name"] else row["embedding_json"]
            try:
                conn.execute(
                    """
                    UPDATE pi_attr_groups
                    SET canonical_name = ?, group_code = ?, status = ?, embedding_json = ?,
                        version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (next_name, next_code, next_status, next_emb, now, group_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"组编码 '{next_code}' 在当前属性作用域下已存在。") from exc
            if next_status != row["status"]:
                self._adjust_v4_group_total_if_seeded_conn(
                    conn,
                    profile_id=str(row["profile_id"]),
                    attr_code=str(row["attr_code"]),
                    status=str(row["status"]),
                    delta=-1,
                    now=now,
                )
                self._adjust_v4_group_total_if_seeded_conn(
                    conn,
                    profile_id=str(row["profile_id"]),
                    attr_code=str(row["attr_code"]),
                    status=str(next_status),
                    delta=1,
                    now=now,
                )
            if canonical_name is not None:
                norm = normalize_alias_key(next_name)
                if norm:
                    existing_al = conn.execute(
                        """
                        SELECT id FROM pi_attr_aliases
                        WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                        """,
                        (row["profile_id"], row["attr_code"], row["scope_key"], norm),
                    ).fetchone()
                    if existing_al is not None:
                        conn.execute(
                            "UPDATE pi_attr_aliases SET group_id = ?, raw_alias = ?, source = 'manual' WHERE id = ?",
                            (group_id, next_name, existing_al["id"]),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO pi_attr_aliases (
                                id, profile_id, attr_code, scope_key, group_id,
                                raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 0, ?, ?)
                            """,
                            (f"als_{uuid.uuid4().hex[:10]}", row["profile_id"], row["attr_code"], row["scope_key"], group_id, next_name, norm, now, now),
                        )
            updated = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (group_id,)).fetchone()
            result = self._row_to_group(conn, updated, include_aliases=True)
        self._notify("group_updated", group_id)
        return result

    def approve_group(self, group_id: str) -> dict[str, Any]:
        return self.update_group(group_id, status="active")

    def merge_groups(self, source_group_ids: list[str], target_group_id: str) -> dict[str, Any]:
        sources = [str(s).strip() for s in source_group_ids if str(s).strip() and str(s).strip() != target_group_id]
        if not sources:
            raise ValueError("At least one sourceGroupId distinct from targetGroupId is required.")
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            target_raw = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (target_group_id,)).fetchone()
            if target_raw is None:
                raise KeyError(f"Target group not found: {target_group_id}")
            self._check_profile_maintenance_conn(conn, str(target_raw["profile_id"]))
            target = self._resolve_group_row_conn(conn, target_group_id)
            assert target is not None
            final_target_id = target["id"]
            if target["status"] == "pending":
                conn.execute("UPDATE pi_attr_groups SET status = 'active' WHERE id = ?", (final_target_id,))
                self._adjust_v4_group_total_if_seeded_conn(
                    conn,
                    profile_id=str(target["profile_id"]),
                    attr_code=str(target["attr_code"]),
                    status="pending",
                    delta=-1,
                    now=now,
                )
                self._adjust_v4_group_total_if_seeded_conn(
                    conn,
                    profile_id=str(target["profile_id"]),
                    attr_code=str(target["attr_code"]),
                    status="active",
                    delta=1,
                    now=now,
                )

            merged_ids: list[str] = []
            for src_id in sources:
                if src_id == final_target_id:
                    continue
                src = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (src_id,)).fetchone()
                if src is None:
                    raise KeyError(f"Source group not found: {src_id}")
                if (
                    src["profile_id"] != target["profile_id"]
                    or src["attr_code"] != target["attr_code"]
                    or src["scope_key"] != target["scope_key"]
                ):
                    raise ValueError(
                        "Cannot merge groups belonging to different profile, attribute, or scope."
                    )

                # Mark source merged and redirect pointer
                conn.execute(
                    """
                    UPDATE pi_attr_groups
                    SET status = 'merged', merged_into_group_id = ?, version = version + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (final_target_id, now, src_id),
                )
                if str(src["status"]) != "merged":
                    self._adjust_v4_group_total_if_seeded_conn(
                        conn,
                        profile_id=str(src["profile_id"]),
                        attr_code=str(src["attr_code"]),
                        status=str(src["status"]),
                        delta=-1,
                        now=now,
                    )
                    self._adjust_v4_group_total_if_seeded_conn(
                        conn,
                        profile_id=str(src["profile_id"]),
                        attr_code=str(src["attr_code"]),
                        status="merged",
                        delta=1,
                        now=now,
                    )
                # Path-compress any previously merged groups pointing to src_id
                conn.execute(
                    """
                    UPDATE pi_attr_groups
                    SET merged_into_group_id = ?, updated_at = ?
                    WHERE merged_into_group_id = ?
                    """,
                    (final_target_id, now, src_id),
                )
                # Move all aliases of src_id to final_target_id
                conn.execute(
                    "UPDATE pi_attr_aliases SET group_id = ? WHERE group_id = ?",
                    (final_target_id, src_id),
                )
                # Ensure source canonical_name is an alias of target
                src_norm = normalize_alias_key(src["canonical_name"])
                if src_norm:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'merge_redirect', 0, ?, ?)
                        """,
                        (
                            f"als_{uuid.uuid4().hex[:10]}",
                            target["profile_id"],
                            target["attr_code"],
                            target["scope_key"],
                            final_target_id,
                            src["canonical_name"],
                            src_norm,
                            now,
                            now,
                        ),
                    )
                # Repoint cached value entries
                conn.execute(
                    "UPDATE pi_value_cache SET group_id = ?, updated_at = ? WHERE group_id = ?",
                    (final_target_id, now, src_id),
                )
                # Cascade immutable parent scopeKey references (e.g. `brand:BRAND_0002` -> `brand:BRAND_0001`)
                if str(src["group_code"]) != str(target["group_code"]):
                    self._cascade_parent_scope_merge_conn(
                        conn,
                        profile_id=str(target["profile_id"]),
                        old_token=f"{src['attr_code']}:{src['group_code']}",
                        new_token=f"{target['attr_code']}:{target['group_code']}",
                        now=now,
                    )
                merged_ids.append(src_id)

            conn.execute(
                "UPDATE pi_attr_groups SET version = version + 1, updated_at = ? WHERE id = ?",
                (now, final_target_id),
            )
            final_row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (final_target_id,)).fetchone()
            target_out = self._row_to_group(conn, final_row, include_aliases=True)
        self._notify("groups_merged", final_target_id, {"mergedIds": merged_ids})
        return {"targetGroup": target_out, "mergedGroupIds": merged_ids}

    def delete_group(self, group_id: str) -> bool:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT profile_id, attr_code, status FROM pi_attr_groups WHERE id = ?",
                (group_id,),
            ).fetchone()
            if row is not None:
                self._check_profile_maintenance_conn(conn, str(row["profile_id"]))
            cur = conn.execute("DELETE FROM pi_attr_groups WHERE id = ?", (group_id,))
            deleted = cur.rowcount > 0
            if deleted and row is not None:
                self._adjust_v4_group_total_if_seeded_conn(
                    conn,
                    profile_id=str(row["profile_id"]),
                    attr_code=str(row["attr_code"]),
                    status=str(row["status"]),
                    delta=-1,
                    now=now,
                )
        if deleted:
            self._notify("group_deleted", group_id)
        return deleted

    def delete_groups(self, group_ids: list[str]) -> list[str]:
        unique_ids = list(dict.fromkeys(str(gid).strip() for gid in group_ids if str(gid).strip()))
        if not unique_ids:
            return []
        now = utc_now_iso()
        deleted_ids: list[str] = []
        with self._lock, closing(self._connect()) as conn, conn:
            for idx in range(0, len(unique_ids), 400):
                chunk = unique_ids[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, profile_id, attr_code, status FROM pi_attr_groups WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for pid_chk in {str(r["profile_id"]) for r in rows}:
                    self._check_profile_maintenance_conn(conn, pid_chk)
                found = [str(r["id"]) for r in rows]
                if found:
                    del_ph = ",".join("?" for _ in found)
                    conn.execute(f"DELETE FROM pi_attr_groups WHERE id IN ({del_ph})", found)
                    for r in rows:
                        self._adjust_v4_group_total_if_seeded_conn(
                            conn,
                            profile_id=str(r["profile_id"]),
                            attr_code=str(r["attr_code"]),
                            status=str(r["status"]),
                            delta=-1,
                            now=now,
                        )
                    deleted_ids.extend(found)
        if deleted_ids:
            self._notify("groups_deleted", None, {"deletedIds": deleted_ids, "count": len(deleted_ids)})
        return deleted_ids

    def list_aliases(self, group_id: str) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM pi_attr_aliases WHERE group_id = ? ORDER BY hit_count DESC, created_at ASC",
                (group_id,),
            ).fetchall()
            return [self._row_to_alias(r) for r in rows]

    def add_alias(self, group_id: str, raw_alias: str, *, source: str = "manual") -> dict[str, Any]:
        clean = raw_alias.strip()
        norm = normalize_alias_key(clean)
        if not norm:
            raise ValueError("Alias cannot be empty.")
        now = utc_now_iso()
        aid = f"als_{uuid.uuid4().hex[:10]}"
        with self._lock, closing(self._connect()) as conn, conn:
            grp = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (group_id,)).fetchone()
            if grp is None:
                raise KeyError(f"Group not found: {group_id}")
            self._check_profile_maintenance_conn(conn, str(grp["profile_id"]))
            resolved = self._resolve_group_row_conn(conn, group_id)
            assert resolved is not None
            try:
                conn.execute(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        aid,
                        resolved["profile_id"],
                        resolved["attr_code"],
                        resolved["scope_key"],
                        resolved["id"],
                        clean,
                        norm,
                        source,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Alias '{clean}' already belongs to a group in this scope.") from exc
            row = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (aid,)).fetchone()
            result = self._row_to_alias(row)
        self._notify("alias_added", aid, {"groupId": group_id})
        return result

    def delete_alias(self, alias_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            arow = conn.execute("SELECT profile_id FROM pi_attr_aliases WHERE id = ?", (alias_id,)).fetchone()
            if arow is not None:
                self._check_profile_maintenance_conn(conn, str(arow["profile_id"]))
            cur = conn.execute("DELETE FROM pi_attr_aliases WHERE id = ?", (alias_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._notify("alias_deleted", alias_id)
        return deleted

    # ------------------------------------------------------------------
    # Open-Schema Discovery Inbox
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_discovery(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
            "suggestedCode": row["suggested_code"],
            "suggestedLabel": row["suggested_label"],
            "occurrenceCount": int(row["occurrence_count"]),
            "sampleValues": _json_loads(row["sample_values_json"], []),
            "sampleEvidences": _json_loads(row["sample_evidences_json"], []),
            "status": row["status"],
            "adoptedAttrCode": row["adopted_attr_code"],
            "firstSeenAt": row["first_seen_at"],
            "lastSeenAt": row["last_seen_at"],
        }

    def record_discoveries(self, profile_id: str, discoveries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not discoveries:
            return []
        now = utc_now_iso()
        saved: list[dict[str, Any]] = []
        with self._lock, closing(self._connect()) as conn, conn:
            prof = conn.execute(
                "SELECT ignored_discovery_keys_json FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if prof is None:
                return []
            ignored_set = {
                normalize_alias_key(k)
                for k in _json_loads(prof["ignored_discovery_keys_json"], [])
                if str(k).strip()
            }
            existing_attrs = {
                normalize_alias_key(a["code"]) for a in self._effective_attributes(conn, profile_id)
            } | {
                normalize_alias_key(a["label"]) for a in self._effective_attributes(conn, profile_id)
            }

            for item in discoveries:
                raw_code = str(item.get("suggestedCode") or item.get("suggestedLabel") or "").strip()
                if not raw_code:
                    continue
                code = slugify_code(raw_code, fallback="discovered")
                label = str(item.get("suggestedLabel") or code).strip()
                if (
                    normalize_alias_key(code) in ignored_set
                    or normalize_alias_key(label) in ignored_set
                    or normalize_alias_key(code) in existing_attrs
                    or normalize_alias_key(label) in existing_attrs
                ):
                    continue

                raw_val = item.get("rawValue")
                val_str = str(raw_val).strip() if raw_val is not None else ""
                ev_entry = {
                    "rawValue": val_str,
                    "evidence": str(item.get("evidence") or "").strip(),
                    "source": str(item.get("source") or "text"),
                    "reason": str(item.get("reason") or "").strip(),
                }

                row = conn.execute(
                    "SELECT * FROM pi_discoveries WHERE profile_id = ? AND suggested_code = ?",
                    (profile_id, code),
                ).fetchone()
                if row is None:
                    did = f"disc_{uuid.uuid4().hex[:10]}"
                    vals = [val_str] if val_str else []
                    evs = [ev_entry]
                    conn.execute(
                        """
                        INSERT INTO pi_discoveries (
                            id, profile_id, suggested_code, suggested_label, occurrence_count,
                            sample_values_json, sample_evidences_json, status, adopted_attr_code,
                            first_seen_at, last_seen_at
                        ) VALUES (?, ?, ?, ?, 1, ?, ?, 'open', NULL, ?, ?)
                        """,
                        (did, profile_id, code, label, _json_dumps(vals), _json_dumps(evs), now, now),
                    )
                    saved_row = conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (did,)).fetchone()
                    saved.append(self._row_to_discovery(saved_row))
                else:
                    if row["status"] == "ignored":
                        continue
                    vals = _json_loads(row["sample_values_json"], [])
                    if val_str and val_str not in vals and len(vals) < 20:
                        vals.append(val_str)
                    evs = _json_loads(row["sample_evidences_json"], [])
                    if len(evs) < 10:
                        evs.append(ev_entry)
                    conn.execute(
                        """
                        UPDATE pi_discoveries
                        SET occurrence_count = occurrence_count + 1,
                            suggested_label = CASE WHEN suggested_label = suggested_code AND ? != '' THEN ? ELSE suggested_label END,
                            sample_values_json = ?,
                            sample_evidences_json = ?,
                            last_seen_at = ?
                        WHERE id = ?
                        """,
                        (label, label, _json_dumps(vals), _json_dumps(evs), now, row["id"]),
                    )
                    saved_row = conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (row["id"],)).fetchone()
                    saved.append(self._row_to_discovery(saved_row))
        if saved:
            self._notify("discoveries_recorded", profile_id, {"count": len(saved)})
        return saved

    def list_discoveries(
        self,
        *,
        profile_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._borrow_readonly_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM pi_discoveries {where} ORDER BY occurrence_count DESC, last_seen_at DESC",
                params,
            ).fetchall()
            return [self._row_to_discovery(r) for r in rows]

    def adopt_discovery(self, discovery_id: str, attr_config: dict[str, Any]) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (discovery_id,)).fetchone()
            if row is None:
                raise KeyError(f"Discovery not found: {discovery_id}")
            disc = self._row_to_discovery(row)

        payload = dict(attr_config)
        payload["code"] = slugify_code(str(payload.get("code") or disc["suggestedCode"]), fallback="attr")
        payload["label"] = str(payload.get("label") or disc["suggestedLabel"]).strip() or payload["code"]

        created_attr = self.upsert_attribute(disc["profileId"], payload)
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE pi_discoveries
                SET status = 'adopted', adopted_attr_code = ?, last_seen_at = ?
                WHERE id = ?
                """,
                (created_attr["code"], now, discovery_id),
            )
            updated_disc = self._row_to_discovery(
                conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (discovery_id,)).fetchone()
            )
        self._notify("discovery_adopted", discovery_id, {"profileId": disc["profileId"], "attrCode": created_attr["code"]})
        return {"discovery": updated_disc, "attribute": created_attr}

    def ignore_discovery(self, discovery_id: str) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (discovery_id,)).fetchone()
            if row is None:
                raise KeyError(f"Discovery not found: {discovery_id}")
            profile_id = row["profile_id"]
            prof = conn.execute(
                "SELECT ignored_discovery_keys_json FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            ignored = _json_loads(prof["ignored_discovery_keys_json"], []) if prof else []
            for token in (row["suggested_code"], row["suggested_label"]):
                if token and token not in ignored:
                    ignored.append(token)
            conn.execute(
                """
                UPDATE pi_profiles
                SET ignored_discovery_keys_json = ?, version = version + 1, updated_at = ?
                WHERE id = ?
                """,
                (_json_dumps(ignored), now, profile_id),
            )
            conn.execute(
                "UPDATE pi_discoveries SET status = 'ignored', last_seen_at = ? WHERE id = ?",
                (now, discovery_id),
            )
            updated = self._row_to_discovery(
                conn.execute("SELECT * FROM pi_discoveries WHERE id = ?", (discovery_id,)).fetchone()
            )
        self._notify("discovery_ignored", discovery_id, {"profileId": profile_id})
        return updated

    # ------------------------------------------------------------------
    # Processed Items & Content-Hash Cache
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
            "profileVersion": int(row["profile_version"]),
            "sourceDataset": row["source_dataset"],
            "sourceRecordId": row["source_record_id"],
            "inputText": row["input_text"],
            "inputImages": _json_loads(row["input_images_json"], []),
            "attributes": _json_loads(row["attributes_json"], {}),
            "groups": _json_loads(row["groups_json"], {}),
            "discoveredAttributes": _json_loads(row["discovered_attributes_json"], []),
            "matchedNodePath": _json_loads(row["matched_node_path_json"], []),
            "trace": _json_loads(row["trace_json"], {}),
            "contentHash": row["content_hash"],
            "imageTriggered": bool(row["image_triggered"]),
            "lastAttemptStatus": row["last_attempt_status"],
            "lastAttemptError": row["last_attempt_error"],
            "lastAttemptAt": row["last_attempt_at"],
            "status": row["status"],
            "errorMessage": row["error_message"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def find_cached_item(self, profile_id: str, profile_version: int, content_hash: str) -> dict[str, Any] | None:
        if not content_hash:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT * FROM pi_items
                WHERE profile_id = ? AND profile_version = ? AND content_hash = ? AND status = 'completed'
                ORDER BY updated_at DESC LIMIT 1
                """,
                (profile_id, profile_version, content_hash),
            ).fetchone()
            return self._row_to_item(row) if row else None

    def save_item(
        self,
        *,
        profile_id: str,
        profile_version: int,
        input_text: str,
        input_images: list[str],
        attributes: dict[str, Any],
        groups: dict[str, Any],
        discovered_attributes: list[dict[str, Any]],
        trace: dict[str, Any],
        content_hash: str,
        image_triggered: bool,
        matched_node_path: list[dict[str, Any]] | None = None,
        source_dataset: str | None = None,
        source_record_id: str | None = None,
        status: str = "completed",
        error_message: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        iid = f"item_{uuid.uuid4().hex[:12]}"
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, profile_id)
            conn.execute(
                """
                INSERT INTO pi_items (
                    id, profile_id, profile_version, source_dataset, source_record_id,
                    input_text, input_images_json, attributes_json, groups_json,
                    discovered_attributes_json, matched_node_path_json, trace_json, content_hash, image_triggered,
                    status, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iid,
                    profile_id,
                    profile_version,
                    source_dataset,
                    source_record_id,
                    input_text,
                    _json_dumps(input_images),
                    _json_dumps(attributes),
                    _json_dumps(groups),
                    _json_dumps(discovered_attributes),
                    _json_dumps(matched_node_path or []),
                    _json_dumps(trace),
                    content_hash,
                    int(image_triggered),
                    status,
                    error_message,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM pi_items WHERE id = ?", (iid,)).fetchone()
            result = self._row_to_item(row)
        self._notify("item_saved", iid, {"profileId": profile_id, "sourceDataset": source_dataset})
        return result

    def list_items(
        self,
        *,
        profile_id: str | None = None,
        dataset_name: str | None = None,
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        if dataset_name:
            clauses.append("source_dataset = ?")
            params.append(dataset_name)
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append("(input_text LIKE ? OR attributes_json LIKE ? OR groups_json LIKE ?)")
            params.extend((like, like, like))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, closing(self._connect()) as conn:
            total = int(conn.execute(f"SELECT count(*) AS cnt FROM pi_items {where}", params).fetchone()["cnt"])
            rows = conn.execute(
                f"SELECT * FROM pi_items {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                [*params, max(1, min(limit, 500)), max(0, offset)],
            ).fetchall()
            return {"items": [self._row_to_item(r) for r in rows], "total": total}

    def get_item(self, item_id: str) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pi_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise KeyError(f"Item not found: {item_id}")
            return self._row_to_item(row)

    # ------------------------------------------------------------------
    # Dataset Bindings & Jobs
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_binding(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "datasetName": row["dataset_name"],
            "ruleId": row["rule_id"],
            "profileId": row["profile_id"],
            "textFields": _json_loads(row["text_fields_json"], []),
            "imageFields": _json_loads(row["image_fields_json"], []),
            "autoTrigger": bool(row["auto_trigger"]),
            "enabled": bool(row["enabled"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_bindings(self, *, dataset_name: str | None = None, profile_id: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if dataset_name:
            clauses.append("dataset_name = ?")
            params.append(dataset_name)
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._borrow_readonly_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM pi_dataset_bindings {where} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            return [self._row_to_binding(r) for r in rows]

    def find_auto_trigger_bindings(self, dataset_name: str, rule_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM pi_dataset_bindings
                WHERE dataset_name = ? AND enabled = 1 AND auto_trigger = 1
                """,
                (dataset_name,),
            ).fetchall()
            matched: list[dict[str, Any]] = []
            for r in rows:
                if r["rule_id"] and rule_id and r["rule_id"] != rule_id:
                    continue
                matched.append(self._row_to_binding(r))
            return matched

    def create_binding(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        bid = f"bind_{uuid.uuid4().hex[:10]}"
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._check_profile_maintenance_conn(conn, data["profileId"])
            if conn.execute("SELECT id FROM pi_profiles WHERE id = ?", (data["profileId"],)).fetchone() is None:
                raise KeyError(f"Profile not found: {data['profileId']}")
            conn.execute(
                """
                INSERT INTO pi_dataset_bindings (
                    id, dataset_name, rule_id, profile_id, text_fields_json, image_fields_json,
                    auto_trigger, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    str(data["datasetName"]).strip(),
                    data.get("ruleId") or None,
                    data["profileId"],
                    _json_dumps(data.get("textFields") or []),
                    _json_dumps(data.get("imageFields") or []),
                    int(bool(data.get("autoTrigger", False))),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM pi_dataset_bindings WHERE id = ?", (bid,)).fetchone()
            result = self._row_to_binding(row)
        self._notify("binding_created", bid)
        return result

    def update_binding(self, binding_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            owner = conn.execute("SELECT profile_id FROM pi_dataset_bindings WHERE id=?", (binding_id,)).fetchone()
            if owner:
                self._check_profile_maintenance_conn(conn, owner[0])
            if patch.get("profileId"):
                self._check_profile_maintenance_conn(conn, patch["profileId"])
            row = conn.execute("SELECT * FROM pi_dataset_bindings WHERE id = ?", (binding_id,)).fetchone()
            if row is None:
                raise KeyError(f"Binding not found: {binding_id}")
            cur = self._row_to_binding(row)
            merged = {**cur}
            for k, v in patch.items():
                if v is not None:
                    merged[k] = v
            conn.execute(
                """
                UPDATE pi_dataset_bindings
                SET dataset_name = ?, rule_id = ?, profile_id = ?, text_fields_json = ?,
                    image_fields_json = ?, auto_trigger = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(merged["datasetName"]).strip(),
                    merged.get("ruleId") or None,
                    merged["profileId"],
                    _json_dumps(merged.get("textFields") or []),
                    _json_dumps(merged.get("imageFields") or []),
                    int(bool(merged.get("autoTrigger", False))),
                    int(bool(merged.get("enabled", True))),
                    now,
                    binding_id,
                ),
            )
            updated = self._row_to_binding(
                conn.execute("SELECT * FROM pi_dataset_bindings WHERE id = ?", (binding_id,)).fetchone()
            )
        self._notify("binding_updated", binding_id)
        return updated

    def delete_binding(self, binding_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            owner = conn.execute("SELECT profile_id FROM pi_dataset_bindings WHERE id=?", (binding_id,)).fetchone()
            if owner:
                self._check_profile_maintenance_conn(conn, owner[0])
            cur = conn.execute("DELETE FROM pi_dataset_bindings WHERE id = ?", (binding_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._notify("binding_deleted", binding_id)
        return deleted

    _COMPACT_JOB_OMIT_PARAMS = frozenset({"attempts", "redo", "redoInputs", "config"})

    @classmethod
    def _row_to_job(cls, row: sqlite3.Row, *, compact: bool = False) -> dict[str, Any]:
        keys = row.keys()
        resume_cursor_raw = row["resume_cursor_json"] if "resume_cursor_json" in keys else None
        job_params_raw = row["job_params_json"] if "job_params_json" in keys else None
        job_params = _json_loads(job_params_raw, None) if job_params_raw else None
        if compact and isinstance(job_params, dict):
            job_params = {k: v for k, v in job_params.items() if k not in cls._COMPACT_JOB_OMIT_PARAMS}
        extra = {}
        if "v4_kind" in keys and row["v4_kind"]:
            extra = {"v4Kind": row["v4_kind"], "nextJobId": row["v4_next_job_id"]}
        return {
            **extra,
            "id": row["id"],
            "profileId": row["profile_id"],
            "datasetName": row["dataset_name"],
            "ruleId": row["rule_id"],
            "bindingId": row["binding_id"],
            "triggerSource": row["trigger_source"],
            "resumedFrom": row["resumed_from"] if "resumed_from" in keys else None,
            "status": row["status"],
            "total": int(row["total"]),
            "processed": int(row["processed"]),
            "succeeded": int(row["succeeded"]),
            "failed": int(row["failed"]),
            "skippedCount": int(row["skipped_count"] or 0) if "skipped_count" in keys else 0,
            "cacheHitCount": int(row["cache_hit_count"]),
            "imageTriggeredCount": int(row["image_triggered_count"]),
            "dictHitCount": int(row["dict_hit_count"]),
            "llmGroupCalls": int(row["llm_group_calls"]),
            "newGroupsCreated": int(row["new_groups_created"]),
            "discoveriesFound": int(row["discoveries_found"]),
            "resumeCursor": _json_loads(resume_cursor_raw, None) if resume_cursor_raw else None,
            "jobParams": job_params,
            "cancelRequested": bool(row["cancel_requested"]) if "cancel_requested" in keys else False,
            "errorMessage": row["error_message"],
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
            "createdAt": row["created_at"],
        }

    def create_job(
        self,
        *,
        profile_id: str,
        dataset_name: str,
        total: int = 0,
        rule_id: str | None = None,
        binding_id: str | None = None,
        trigger_source: str = "manual",
        resumed_from: str | None = None,
        resume_cursor: dict[str, Any] | None = None,
        job_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        jid = f"pijob_{uuid.uuid4().hex[:10]}"
        cursor_json = _json_dumps(resume_cursor) if resume_cursor is not None else None
        params_json = _json_dumps(job_params) if job_params is not None else None
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_jobs (
                    id, profile_id, dataset_name, rule_id, binding_id, trigger_source,
                    resumed_from, status, total, resume_cursor_json, job_params_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    jid,
                    profile_id,
                    dataset_name,
                    rule_id,
                    binding_id,
                    trigger_source,
                    resumed_from,
                    int(total),
                    cursor_json,
                    params_json,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (jid,)).fetchone()
            result = self._row_to_job(row)
        self._notify("job_created", jid, {"datasetName": dataset_name})
        return result

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any]:
        col_map = {
            "status": "status",
            "total": "total",
            "processed": "processed",
            "succeeded": "succeeded",
            "failed": "failed",
            "skippedCount": "skipped_count",
            "cacheHitCount": "cache_hit_count",
            "imageTriggeredCount": "image_triggered_count",
            "dictHitCount": "dict_hit_count",
            "llmGroupCalls": "llm_group_calls",
            "newGroupsCreated": "new_groups_created",
            "discoveriesFound": "discoveries_found",
            "resumeCursor": "resume_cursor_json",
            "jobParams": "job_params_json",
            "resumedFrom": "resumed_from",
            "cancelRequested": "cancel_requested",
            "errorMessage": "error_message",
            "startedAt": "started_at",
            "finishedAt": "finished_at",
        }
        json_cols = {"resumeCursor", "jobParams"}
        bool_cols = {"cancelRequested"}
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k in col_map:
                sets.append(f"{col_map[k]} = ?")
                if k in json_cols:
                    params.append(_json_dumps(v) if v is not None else None)
                elif k in bool_cols:
                    params.append(1 if v else 0)
                else:
                    params.append(v)
        if not sets:
            return self.get_job(job_id)
        params.append(job_id)
        with self._lock, closing(self._connect()) as conn, conn:
            updated = conn.execute(f"UPDATE pi_jobs SET {', '.join(sets)} WHERE id = ? AND v4_kind IS NULL", params)
            row = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            if updated.rowcount != 1:
                raise ValueError("V4 jobs require a conditional checkpoint")
            result = self._row_to_job(row)
        self._notify("job_updated", job_id, {"status": result["status"]})
        return result

    def is_job_cancel_requested(self, job_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT cancel_requested FROM pi_jobs WHERE id = ?", (job_id,)).fetchone()
            return bool(row and row["cancel_requested"])

    def list_jobs(
        self,
        *,
        profile_id: str | None = None,
        limit: int = 50,
        compact: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._borrow_readonly_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM pi_jobs {where} ORDER BY created_at DESC LIMIT ?",
                [*params, max(1, min(limit, 200))],
            ).fetchall()
            return [self._row_to_job(r, compact=compact) for r in rows]

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._borrow_readonly_conn() as conn:
            conn.execute("BEGIN")
            try:
                row = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (job_id,)).fetchone()
                if row is None:
                    ticket = conn.execute("""SELECT profile_id,binding_id,payload_json,created_at FROM pi_v4_inbox
                        WHERE ticket_id=? AND part_no=0 AND kind='queued'""", (job_id,)).fetchone()
                    if ticket is None:
                        raise KeyError(f"Job not found: {job_id}")
                    meta = json.loads(ticket["payload_json"])["meta"]
                    result = dict(id=job_id, profileId=ticket["profile_id"], bindingId=ticket["binding_id"],
                                  datasetName=meta["scope"]["datasetName"], status="queued", v4Kind="manifest",
                                  total=meta["count"], processed=0, createdAt=ticket["created_at"])
                else:
                    result = self._row_to_job(row)
                if result.get("v4Kind"):
                    locked = conn.execute("SELECT maintenance_job_id FROM pi_profiles WHERE id=?",
                                          (result["profileId"],)).fetchone()
                    if locked and locked[0] and result["status"] in ("queued", "running"):
                        result["waitingMaintenance"] = True
                return result
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Signed Semantic Edge Cache, Concept Cards, Subtype DAG & Ledger
    # ------------------------------------------------------------------

    def _cascade_parent_scope_merge_conn(
        self,
        conn: sqlite3.Connection,
        *,
        profile_id: str,
        old_token: str,
        new_token: str,
        now: str,
    ) -> None:
        """Migrate/merge child scoped groups & caches when a parent group merges into another."""
        if not old_token or not new_token or old_token == new_token:
            return
        rows = conn.execute(
            """
            SELECT DISTINCT scope_key FROM pi_attr_groups
            WHERE profile_id = ? AND (
                scope_key = ? OR scope_key LIKE ? OR scope_key LIKE ? OR scope_key LIKE ?
            )
            """,
            (profile_id, old_token, f"{old_token}|%", f"%|{old_token}|%", f"%|{old_token}"),
        ).fetchall()
        for r in rows:
            old_sk = str(r["scope_key"])
            parts = old_sk.split("|")
            new_parts = [new_token if p == old_token else p for p in parts]
            new_sk = "|".join(new_parts)
            if new_sk == old_sk:
                continue

            src_groups = conn.execute(
                "SELECT * FROM pi_attr_groups WHERE profile_id = ? AND scope_key = ?",
                (profile_id, old_sk),
            ).fetchall()
            for sg in src_groups:
                sg_id = str(sg["id"])
                ac = str(sg["attr_code"])
                # Check if target scope already has an active group matching canonical or any alias
                tgt_match = conn.execute(
                    """
                    SELECT g.* FROM pi_attr_groups g
                    WHERE g.profile_id = ? AND g.attr_code = ? AND g.scope_key = ? AND g.status != 'merged'
                      AND (g.canonical_name = ? OR EXISTS (
                          SELECT 1 FROM pi_attr_aliases a
                          WHERE a.group_id = g.id AND a.normalized_alias = ?
                      ))
                    LIMIT 1
                    """,
                    (profile_id, ac, new_sk, sg["canonical_name"], normalize_alias_key(sg["canonical_name"])),
                ).fetchone()
                if tgt_match is not None and sg["status"] != "merged":
                    tgt_gid = str(tgt_match["id"])
                    # Move non-colliding aliases, redirect observations on colliding aliases
                    s_aliases = conn.execute("SELECT * FROM pi_attr_aliases WHERE group_id = ?", (sg_id,)).fetchall()
                    for sa in s_aliases:
                        t_al = conn.execute(
                            """
                            SELECT id FROM pi_attr_aliases
                            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                            """,
                            (profile_id, ac, new_sk, sa["normalized_alias"]),
                        ).fetchone()
                        if t_al is not None:
                            # Repoint observations to existing target alias
                            obs_rows = conn.execute(
                                "SELECT * FROM pi_item_observations WHERE profile_id = ? AND alias_id = ?",
                                (profile_id, sa["id"]),
                            ).fetchall()
                            for ob in obs_rows:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO pi_item_observations (
                                        profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (profile_id, ob["item_key"], ac, new_sk, t_al["id"], ob["source"], now),
                                )
                            conn.execute("DELETE FROM pi_item_observations WHERE profile_id = ? AND alias_id = ?", (profile_id, sa["id"]))
                            conn.execute("DELETE FROM pi_attr_aliases WHERE id = ?", (sa["id"],))
                        else:
                            conn.execute(
                                "UPDATE pi_attr_aliases SET group_id = ?, scope_key = ? WHERE id = ?",
                                (tgt_gid, new_sk, sa["id"]),
                            )
                            conn.execute(
                                "UPDATE pi_item_observations SET scope_key = ? WHERE profile_id = ? AND alias_id = ?",
                                (new_sk, profile_id, sa["id"]),
                            )
                    conn.execute(
                        "UPDATE pi_attr_groups SET status = 'merged', merged_into_group_id = ?, version = version + 1, updated_at = ? WHERE id = ?",
                        (tgt_gid, now, sg_id),
                    )
                    conn.execute(
                        "UPDATE pi_value_cache SET group_id = ?, scope_key = ?, updated_at = ? WHERE group_id = ?",
                        (tgt_gid, new_sk, now, sg_id),
                    )
                else:
                    # Ensure unique group_code in new_sk
                    new_gcode = str(sg["group_code"])
                    code_hit = conn.execute(
                        "SELECT 1 FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?",
                        (profile_id, ac, new_sk, new_gcode),
                    ).fetchone()
                    if code_hit is not None:
                        new_gcode = self._generate_group_code(conn, profile_id, ac, new_sk)
                    conn.execute(
                        "UPDATE pi_attr_groups SET scope_key = ?, group_code = ?, updated_at = ? WHERE id = ?",
                        (new_sk, new_gcode, now, sg_id),
                    )
                    s_aliases = conn.execute("SELECT * FROM pi_attr_aliases WHERE group_id = ?", (sg_id,)).fetchall()
                    for sa in s_aliases:
                        t_al = conn.execute(
                            """
                            SELECT id FROM pi_attr_aliases
                            WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ? AND id != ?
                            """,
                            (profile_id, ac, new_sk, sa["normalized_alias"], sa["id"]),
                        ).fetchone()
                        if t_al is not None:
                            obs_rows = conn.execute(
                                "SELECT * FROM pi_item_observations WHERE profile_id = ? AND alias_id = ?",
                                (profile_id, sa["id"]),
                            ).fetchall()
                            for ob in obs_rows:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO pi_item_observations (
                                        profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (profile_id, ob["item_key"], ac, new_sk, t_al["id"], ob["source"], now),
                                )
                            conn.execute("DELETE FROM pi_item_observations WHERE profile_id = ? AND alias_id = ?", (profile_id, sa["id"]))
                            conn.execute("DELETE FROM pi_attr_aliases WHERE id = ?", (sa["id"],))
                        else:
                            conn.execute("UPDATE pi_attr_aliases SET scope_key = ? WHERE id = ?", (new_sk, sa["id"]))
                            conn.execute(
                                "UPDATE pi_item_observations SET scope_key = ? WHERE profile_id = ? AND alias_id = ?",
                                (new_sk, profile_id, sa["id"]),
                            )
                    conn.execute("DELETE FROM pi_value_cache WHERE profile_id = ? AND attr_code = ? AND scope_key = ?", (profile_id, ac, old_sk))
            conn.execute("DELETE FROM pi_taxonomy_edges WHERE profile_id = ? AND scope_key = ?", (profile_id, old_sk))

    def get_semantic_edges(
        self,
        *,
        profile_id: str,
        domain_key: str,
        scope_key: str = "",
        policy_hash: str = "",
        unsure_ttl_sec: int = 300,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM pi_semantic_edges
                WHERE profile_id = ? AND domain_key = ? AND scope_key = ? AND policy_hash = ?
                """,
                (profile_id, domain_key, scope_key, policy_hash),
            ).fetchall()
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            rel = str(r["relation"])
            if rel == "UNSURE":
                if unsure_ttl_sec <= 0:
                    continue
                try:
                    ts = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if (now_dt - ts).total_seconds() > unsure_ttl_sec:
                        continue
                except Exception:
                    continue
            out[(str(r["left_key"]), str(r["right_key"]))] = {
                "leftKey": str(r["left_key"]),
                "rightKey": str(r["right_key"]),
                "relation": rel,
                "broaderKey": str(r["broader_key"] or ""),
                "witnessText": str(r["witness_text"] or ""),
                "detail": _json_loads(r["detail_json"], {}),
            }
        return out

    def upsert_semantic_edges(
        self,
        *,
        profile_id: str,
        domain_key: str,
        scope_key: str = "",
        policy_hash: str = "",
        edges: list[dict[str, Any]],
    ) -> None:
        if not edges:
            return
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            for e in edges:
                lk, rk = str(e["leftKey"]), str(e["rightKey"])
                if lk > rk:
                    lk, rk = rk, lk
                rel = str(e["relation"])
                # Never overwrite a definitive cached edge with UNSURE; allow definitive verdicts to replace UNSURE
                if rel == "UNSURE":
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_semantic_edges (
                            profile_id, domain_key, scope_key, left_key, right_key, policy_hash,
                            relation, broader_key, witness_text, detail_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            profile_id,
                            domain_key,
                            scope_key,
                            lk,
                            rk,
                            policy_hash,
                            rel,
                            str(e.get("broaderKey") or ""),
                            str(e.get("witnessText") or ""),
                            _json_dumps(e.get("detail") or {}),
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO pi_semantic_edges (
                            profile_id, domain_key, scope_key, left_key, right_key, policy_hash,
                            relation, broader_key, witness_text, detail_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            profile_id,
                            domain_key,
                            scope_key,
                            lk,
                            rk,
                            policy_hash,
                            rel,
                            str(e.get("broaderKey") or ""),
                            str(e.get("witnessText") or ""),
                            _json_dumps(e.get("detail") or {}),
                            now,
                        ),
                    )

    def get_concept_cards(
        self,
        *,
        profile_id: str,
        domain_key: str,
        scope_key: str = "",
        policy_hash: str = "",
    ) -> dict[str, dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT surface_key, card_json FROM pi_concept_cards
                WHERE profile_id = ? AND domain_key = ? AND scope_key = ? AND policy_hash = ?
                """,
                (profile_id, domain_key, scope_key, policy_hash),
            ).fetchall()
        return {str(r["surface_key"]): _json_loads(r["card_json"], {}) for r in rows}

    def upsert_concept_cards(
        self,
        *,
        profile_id: str,
        domain_key: str,
        scope_key: str = "",
        policy_hash: str = "",
        cards: dict[str, dict[str, Any]],
    ) -> None:
        if not cards:
            return
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            for skey, card in cards.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pi_concept_cards (
                        profile_id, domain_key, scope_key, surface_key, policy_hash, card_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (profile_id, domain_key, scope_key, str(skey), policy_hash, _json_dumps(card), now),
                )

    def replace_taxonomy_edges(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str = "",
        edges: list[tuple[str, str]],
    ) -> None:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM pi_taxonomy_edges WHERE profile_id = ? AND attr_code = ? AND scope_key = ?",
                (profile_id, attr_code, scope_key),
            )
            for child_gid, parent_gid in sorted(set(edges)):
                if not child_gid or not parent_gid or child_gid == parent_gid:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO pi_taxonomy_edges (
                        profile_id, attr_code, scope_key, child_group_id, parent_group_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (profile_id, attr_code, scope_key, child_gid, parent_gid, now),
                )

    def list_taxonomy_edges(
        self,
        *,
        profile_id: str,
        attr_code: str | None = None,
        scope_key: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["profile_id = ?"]
        params: list[Any] = [profile_id]
        if attr_code is not None:
            clauses.append("attr_code = ?")
            params.append(attr_code)
        if scope_key is not None:
            clauses.append("scope_key = ?")
            params.append(scope_key)
        where = " AND ".join(clauses)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM pi_taxonomy_edges WHERE {where} ORDER BY attr_code, scope_key, child_group_id, parent_group_id",
                params,
            ).fetchall()
        return [
            {
                "profileId": r["profile_id"],
                "attrCode": r["attr_code"],
                "scopeKey": r["scope_key"],
                "childGroupId": r["child_group_id"],
                "parentGroupId": r["parent_group_id"],
            }
            for r in rows
        ]

    def ensure_alias_row(
        self,
        *,
        profile_id: str,
        attr_code: str,
        group_id: str,
        raw_alias: str,
        scope_key: str = "",
        source: str = "v3_canonicalizer",
    ) -> dict[str, Any]:
        """Ensure alias row exists WITHOUT imperatively mutating hit_count (observation ledger owns hit_count)."""
        norm_key = normalize_alias_key(raw_alias)
        if not norm_key:
            raise ValueError("Alias normalizes to empty string.")
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            resolved = self._resolve_group_row_conn(conn, group_id)
            if resolved is None:
                raise KeyError(f"Group not found: {group_id}")
            final_gid = str(resolved["id"])
            existing = conn.execute(
                """
                SELECT * FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, attr_code, scope_key, norm_key),
            ).fetchone()
            if existing is not None:
                if str(existing["group_id"]) != final_gid:
                    conn.execute(
                        "UPDATE pi_attr_aliases SET group_id = ? WHERE id = ?",
                        (final_gid, existing["id"]),
                    )
                    existing = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (existing["id"],)).fetchone()
                return self._row_to_alias(existing)
            aid = f"als_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO pi_attr_aliases (
                    id, profile_id, attr_code, scope_key, group_id,
                    raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (aid, profile_id, attr_code, scope_key, final_gid, raw_alias.strip(), norm_key, source, now, now),
            )
            created = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (aid,)).fetchone()
            return self._row_to_alias(created)

    def _is_group_manual_locked_conn(self, conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Return True if a group's canonical name is protected by manual confirmation or manual rename."""
        if str(row["status"] or "") == "confirmed":
            return True
        canon_norm = normalize_alias_key(str(row["canonical_name"] or ""))
        if not canon_norm:
            return False
        hit = conn.execute(
            """
            SELECT 1 FROM pi_attr_aliases
            WHERE group_id = ? AND normalized_alias = ? AND source = 'manual'
            LIMIT 1
            """,
            (row["id"], canon_norm),
        ).fetchone()
        return hit is not None

    def rename_group_canonical(
        self,
        group_id: str,
        new_canonical_name: str,
        *,
        force: bool = False,
    ) -> dict[str, Any] | None:
        clean = str(new_canonical_name or "").strip()
        if not clean:
            return None
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            resolved = self._resolve_group_row_conn(conn, group_id)
            if resolved is None:
                return None
            if str(resolved["canonical_name"]) == clean:
                return self._row_to_group(conn, resolved, include_aliases=True)
            if not force and self._is_group_manual_locked_conn(conn, resolved):
                return self._row_to_group(conn, resolved, include_aliases=True)
            conn.execute(
                "UPDATE pi_attr_groups SET canonical_name = ?, version = version + 1, updated_at = ? WHERE id = ?",
                (clean, now, resolved["id"]),
            )
            updated = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (resolved["id"],)).fetchone()
            return self._row_to_group(conn, updated, include_aliases=True) if updated else None

    def resolve_or_create_deterministic_groups_batch(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        canonical_to_members: dict[str, list[str]],
        alias_source: str = "v3_canonicalizer",
    ) -> dict[str, Any]:
        """O(batch_size) single-transaction lookup/create for `code` and `measure` archetypes.

        NEVER scans untouched existing groups in the scope (survives 150,000+ model_code groups in <2ms/chunk!).
        """
        if not canonical_to_members:
            return {"normToGroup": {}, "normToAliasId": {}, "newGroups": 0, "newAliases": 0, "dictHits": 0}

        now = utc_now_iso()
        # Collect every normalized key needed for this batch
        all_norms: set[str] = set()
        for canon, members in canonical_to_members.items():
            cnk = normalize_alias_key(canon)
            if cnk:
                all_norms.add(cnk)
            for m in members:
                mnk = normalize_alias_key(m)
                if mnk:
                    all_norms.add(mnk)

        norm_to_group: dict[str, dict[str, Any]] = {}
        norm_to_alias_id: dict[str, str] = {}
        new_groups = 0
        new_aliases = 0
        dict_hits = 0

        with self._lock, closing(self._connect()) as conn, conn:
            # 1. Bulk-lookup ONLY the normalized keys present in this chunk (indexed O(chunk)!)
            existing_alias_by_norm: dict[str, sqlite3.Row] = {}
            norm_list = sorted(all_norms)
            for idx in range(0, len(norm_list), 400):
                chunk = norm_list[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT * FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias IN ({ph})
                    """,
                    [profile_id, attr_code, scope_key, *chunk],
                ).fetchall()
                for r in rows:
                    existing_alias_by_norm[str(r["normalized_alias"])] = r

            # Pre-fetch group rows for all hit aliases in bulk
            hit_gids = sorted({str(r["group_id"]) for r in existing_alias_by_norm.values()})
            resolved_group_cache: dict[str, dict[str, Any]] = {}
            for gid in hit_gids:
                grow = self._resolve_group_row_conn(conn, gid)
                if grow is not None:
                    resolved_group_cache[gid] = {
                        "id": str(grow["id"]),
                        "profileId": str(grow["profile_id"]),
                        "attrCode": str(grow["attr_code"]),
                        "scopeKey": str(grow["scope_key"]),
                        "groupCode": str(grow["group_code"]),
                        "canonicalName": str(grow["canonical_name"]),
                        "status": str(grow["status"]),
                    }

            # Prepare fast sequence counter ONLY if we need to create new groups
            prefix = slugify_code(attr_code, fallback="grp").upper()[:12]
            seq_idx: int | None = None

            def _next_gcode() -> str:
                nonlocal seq_idx
                if seq_idx is None:
                    cnt_row = conn.execute(
                        "SELECT count(*) AS cnt FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ?",
                        (profile_id, attr_code, scope_key),
                    ).fetchone()
                    seq_idx = int(cnt_row["cnt"]) + 1 if cnt_row else 1
                while True:
                    cand = f"{prefix}_{seq_idx:04d}"
                    seq_idx += 1
                    hit = conn.execute(
                        "SELECT 1 FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?",
                        (profile_id, attr_code, scope_key, cand),
                    ).fetchone()
                    if hit is None:
                        return cand

            for canon in sorted(canonical_to_members.keys()):
                members = sorted(set([canon, *canonical_to_members[canon]]))
                member_norms = [(m, normalize_alias_key(m)) for m in members if normalize_alias_key(m)]
                if not member_norms:
                    continue

                # Check if any member already belongs to an active group
                target_gobj: dict[str, Any] | None = None
                for _m, mnk in member_norms:
                    ar = existing_alias_by_norm.get(mnk)
                    if ar is not None:
                        cand_g = resolved_group_cache.get(str(ar["group_id"]))
                        if cand_g is not None:
                            target_gobj = cand_g
                            break

                if target_gobj is None:
                    gid = f"grp_{uuid.uuid4().hex[:10]}"
                    gcode = _next_gcode()
                    conn.execute(
                        """
                        INSERT INTO pi_attr_groups (
                            id, profile_id, attr_code, scope_key, group_code, canonical_name,
                            status, merged_into_group_id, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, 1, ?, ?)
                        """,
                        (gid, profile_id, attr_code, scope_key, gcode, canon, now, now),
                    )
                    target_gobj = {
                        "id": gid,
                        "profileId": profile_id,
                        "attrCode": attr_code,
                        "scopeKey": scope_key,
                        "groupCode": gcode,
                        "canonicalName": canon,
                        "status": "active",
                    }
                    resolved_group_cache[gid] = target_gobj
                    new_groups += 1
                else:
                    dict_hits += 1

                final_gid = target_gobj["id"]
                for m, mnk in member_norms:
                    existing_ar = existing_alias_by_norm.get(mnk)
                    if existing_ar is not None:
                        aid = str(existing_ar["id"])
                        if str(existing_ar["group_id"]) != final_gid:
                            conn.execute("UPDATE pi_attr_aliases SET group_id = ? WHERE id = ?", (final_gid, aid))
                        norm_to_alias_id[mnk] = aid
                    else:
                        aid = f"als_{uuid.uuid4().hex[:10]}"
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO pi_attr_aliases (
                                id, profile_id, attr_code, scope_key, group_id,
                                raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (aid, profile_id, attr_code, scope_key, final_gid, m.strip(), mnk, alias_source, now, now),
                        )
                        existing_alias_by_norm[mnk] = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (aid,)).fetchone()
                        norm_to_alias_id[mnk] = aid
                        new_aliases += 1
                    norm_to_group[mnk] = target_gobj

        return {
            "normToGroup": norm_to_group,
            "normToAliasId": norm_to_alias_id,
            "newGroups": new_groups,
            "newAliases": new_aliases,
            "dictHits": dict_hits,
        }

    def reconcile_clusters_batch(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str,
        clusters: list[dict[str, Any]],
        subtype_canon_edges: list[tuple[str, str]] | None = None,
        alias_source: str = "v3_canonicalizer",
    ) -> dict[str, Any]:
        """Single-transaction delta materializer for `taxonomic`, `composite`, and `entity` scopes.

        - Ignores `status='merged'` tombstones cleanly.
        - Skips untouched existing aliases in-memory (zero O(N) redundant SQLite writes!).
        - Protects manually edited/confirmed canonical names from automatic overwrite.
        - Prevents two clusters from clobbering the same group ID.
        - Performs all creates, merges, renames, alias inserts, and taxonomy edges atomically.
        """
        now = utc_now_iso()
        new_groups = 0
        new_aliases = 0
        merged_count = 0
        dict_hits = 0
        norm_to_group: dict[str, dict[str, Any]] = {}
        norm_to_alias_id: dict[str, str] = {}
        canon_to_gid: dict[str, str] = {}

        with self._lock, closing(self._connect()) as conn, conn:
            # 1. Load ONLY active (non-merged) groups and their aliases in 2 bulk queries
            g_rows = conn.execute(
                """
                SELECT * FROM pi_attr_groups
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND status != 'merged'
                ORDER BY group_code ASC
                """,
                (profile_id, attr_code, scope_key),
            ).fetchall()
            active_by_id: dict[str, dict[str, Any]] = {}
            manual_locked_ids: set[str] = set()
            for r in g_rows:
                gid = str(r["id"])
                active_by_id[gid] = {
                    "id": gid,
                    "profileId": str(r["profile_id"]),
                    "attrCode": str(r["attr_code"]),
                    "scopeKey": str(r["scope_key"]),
                    "groupCode": str(r["group_code"]),
                    "canonicalName": str(r["canonical_name"]),
                    "status": str(r["status"]),
                }
                if self._is_group_manual_locked_conn(conn, r):
                    manual_locked_ids.add(gid)

            a_rows = conn.execute(
                """
                SELECT * FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ?
                """,
                (profile_id, attr_code, scope_key),
            ).fetchall()
            alias_by_norm: dict[str, tuple[str, str]] = {}  # norm -> (alias_id, active_group_id)
            group_obs_counts: dict[str, int] = {}
            for ar in a_rows:
                raw_gid = str(ar["group_id"])
                if raw_gid not in active_by_id:
                    # Resolve redirect if alias still pointed to merged group
                    res_row = self._resolve_group_row_conn(conn, raw_gid)
                    if res_row is None or str(res_row["id"]) not in active_by_id:
                        continue
                    raw_gid = str(res_row["id"])
                alias_by_norm[str(ar["normalized_alias"])] = (str(ar["id"]), raw_gid)
                group_obs_counts[raw_gid] = group_obs_counts.get(raw_gid, 0) + int(ar["hit_count"] or 0)

            # Also index active canonical names directly
            canon_norm_to_gid: dict[str, str] = {}
            for gid, gobj in active_by_id.items():
                cnk = normalize_alias_key(gobj["canonicalName"])
                if cnk:
                    canon_norm_to_gid[cnk] = gid

            prefix = slugify_code(attr_code, fallback="grp").upper()[:12]
            seq_idx: int | None = None

            def _next_gcode() -> str:
                nonlocal seq_idx
                if seq_idx is None:
                    cnt_row = conn.execute(
                        "SELECT count(*) AS cnt FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ?",
                        (profile_id, attr_code, scope_key),
                    ).fetchone()
                    seq_idx = int(cnt_row["cnt"]) + 1 if cnt_row else 1
                while True:
                    cand = f"{prefix}_{seq_idx:04d}"
                    seq_idx += 1
                    hit = conn.execute(
                        "SELECT 1 FROM pi_attr_groups WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND group_code = ?",
                        (profile_id, attr_code, scope_key, cand),
                    ).fetchone()
                    if hit is None:
                        return cand

            claimed_gids: set[str] = set()
            # Sort larger clusters first so if two clusters somehow overlap one legacy group, the primary cluster claims it cleanly
            ordered_clusters = sorted(
                clusters,
                key=lambda c: (-len(c.get("members") or []), str(c.get("canonicalName") or "")),
            )

            for cl in ordered_clusters:
                canon = str(cl["canonicalName"]).strip()
                members = sorted({str(m).strip() for m in [canon, *(cl.get("members") or [])] if str(m).strip()})
                if not canon or not members:
                    continue

                matched_gids_set: set[str] = set()
                for m in members:
                    mnk = normalize_alias_key(m)
                    if not mnk:
                        continue
                    if mnk in alias_by_norm:
                        gid = alias_by_norm[mnk][1]
                        if gid in active_by_id and gid not in claimed_gids:
                            matched_gids_set.add(gid)
                    elif mnk in canon_norm_to_gid:
                        gid = canon_norm_to_gid[mnk]
                        if gid in active_by_id and gid not in claimed_gids:
                            matched_gids_set.add(gid)

                matched_gids = sorted(
                    matched_gids_set,
                    key=lambda gid: (
                        0 if gid in manual_locked_ids else 1,
                        -group_obs_counts.get(gid, 0),
                        active_by_id[gid]["groupCode"],
                    ),
                )

                if not matched_gids:
                    gid = f"grp_{uuid.uuid4().hex[:10]}"
                    gcode = _next_gcode()
                    conn.execute(
                        """
                        INSERT INTO pi_attr_groups (
                            id, profile_id, attr_code, scope_key, group_code, canonical_name,
                            status, merged_into_group_id, version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'active', NULL, 1, ?, ?)
                        """,
                        (gid, profile_id, attr_code, scope_key, gcode, canon, now, now),
                    )
                    target_gobj = {
                        "id": gid,
                        "profileId": profile_id,
                        "attrCode": attr_code,
                        "scopeKey": scope_key,
                        "groupCode": gcode,
                        "canonicalName": canon,
                        "status": "active",
                    }
                    active_by_id[gid] = target_gobj
                    new_groups += 1
                else:
                    target_gid = matched_gids[0]
                    target_gobj = active_by_id[target_gid]
                    dict_hits += 1
                    src_gids = matched_gids[1:]
                    if src_gids:
                        for src_id in src_gids:
                            src_g = active_by_id.pop(src_id, None)
                            if src_g is None:
                                continue
                            conn.execute(
                                "UPDATE pi_attr_groups SET status = 'merged', merged_into_group_id = ?, version = version + 1, updated_at = ? WHERE id = ?",
                                (target_gid, now, src_id),
                            )
                            conn.execute(
                                "UPDATE pi_attr_groups SET merged_into_group_id = ?, updated_at = ? WHERE merged_into_group_id = ?",
                                (target_gid, now, src_id),
                            )
                            conn.execute(
                                "UPDATE pi_attr_aliases SET group_id = ? WHERE group_id = ?",
                                (target_gid, src_id),
                            )
                            conn.execute(
                                "UPDATE pi_value_cache SET group_id = ?, updated_at = ? WHERE group_id = ?",
                                (target_gid, now, src_id),
                            )
                            # Update in-memory alias_by_norm map
                            for nk_k, (aid_v, gid_v) in list(alias_by_norm.items()):
                                if gid_v == src_id:
                                    alias_by_norm[nk_k] = (aid_v, target_gid)
                            if src_g["groupCode"] != target_gobj["groupCode"]:
                                self._cascade_parent_scope_merge_conn(
                                    conn,
                                    profile_id=profile_id,
                                    old_token=f"{attr_code}:{src_g['groupCode']}",
                                    new_token=f"{attr_code}:{target_gobj['groupCode']}",
                                    now=now,
                                )
                            merged_count += 1
                        conn.execute(
                            "UPDATE pi_attr_groups SET version = version + 1, updated_at = ? WHERE id = ?",
                            (now, target_gid),
                        )

                    # Only rename if NOT manual-locked AND canonical actually differs
                    if target_gobj["canonicalName"] != canon and target_gid not in manual_locked_ids:
                        conn.execute(
                            "UPDATE pi_attr_groups SET canonical_name = ?, version = version + 1, updated_at = ? WHERE id = ?",
                            (canon, now, target_gid),
                        )
                        target_gobj["canonicalName"] = canon

                final_gid = target_gobj["id"]
                claimed_gids.add(final_gid)
                canon_to_gid[canon] = final_gid
                canon_to_gid[target_gobj["canonicalName"]] = final_gid

                # Insert/repoint ONLY missing or moved aliases (skips untouched existing aliases -> ZERO redundant writes!)
                for m in members:
                    mnk = normalize_alias_key(m)
                    if not mnk:
                        continue
                    existing_pair = alias_by_norm.get(mnk)
                    if existing_pair is not None:
                        aid, cur_gid = existing_pair
                        if cur_gid != final_gid:
                            conn.execute("UPDATE pi_attr_aliases SET group_id = ? WHERE id = ?", (final_gid, aid))
                            alias_by_norm[mnk] = (aid, final_gid)
                        norm_to_alias_id[mnk] = aid
                    else:
                        aid = f"als_{uuid.uuid4().hex[:10]}"
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO pi_attr_aliases (
                                id, profile_id, attr_code, scope_key, group_id,
                                raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (aid, profile_id, attr_code, scope_key, final_gid, m, mnk, alias_source, now, now),
                        )
                        row_chk = conn.execute(
                            "SELECT id FROM pi_attr_aliases WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?",
                            (profile_id, attr_code, scope_key, mnk),
                        ).fetchone()
                        real_aid = str(row_chk["id"]) if row_chk is not None else aid
                        alias_by_norm[mnk] = (real_aid, final_gid)
                        norm_to_alias_id[mnk] = real_aid
                        new_aliases += 1
                    norm_to_group[mnk] = target_gobj

            # Persist subtype taxonomy edges atomically inside the SAME transaction!
            if subtype_canon_edges is not None:
                gid_edges: list[tuple[str, str]] = []
                for ch_c, pa_c in subtype_canon_edges:
                    cgid = canon_to_gid.get(ch_c)
                    pgid = canon_to_gid.get(pa_c)
                    if cgid and pgid and cgid != pgid:
                        gid_edges.append((cgid, pgid))
                conn.execute(
                    "DELETE FROM pi_taxonomy_edges WHERE profile_id = ? AND attr_code = ? AND scope_key = ?",
                    (profile_id, attr_code, scope_key),
                )
                for cgid, pgid in sorted(set(gid_edges)):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_taxonomy_edges (
                            profile_id, attr_code, scope_key, child_group_id, parent_group_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (profile_id, attr_code, scope_key, cgid, pgid, now),
                    )

        return {
            "normToGroup": norm_to_group,
            "normToAliasId": norm_to_alias_id,
            "newGroups": new_groups,
            "newAliases": new_aliases,
            "mergedGroups": merged_count,
            "dictHits": dict_hits,
        }

    def record_item_observations(
        self,
        *,
        profile_id: str,
        item_keys_to_replace: list[str],
        observations: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Atomically record item->alias observations and recompute exact COUNT(DISTINCT item_key) hit counts
        ONLY for affected alias IDs (O(chunk_size), never scanning all 150k aliases in the scope!).
        """
        now = utc_now_iso()
        touched_alias_ids: set[str] = set()
        touched_scopes: set[tuple[str, str]] = set()
        with self._lock, closing(self._connect()) as conn, conn:
            unique_iks = [ik for ik in sorted(set(item_keys_to_replace)) if ik]
            for idx in range(0, len(unique_iks), 400):
                chunk = unique_iks[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                prev = conn.execute(
                    f"SELECT DISTINCT alias_id, attr_code, scope_key FROM pi_item_observations WHERE profile_id = ? AND item_key IN ({ph})",
                    [profile_id, *chunk],
                ).fetchall()
                for r in prev:
                    touched_alias_ids.add(str(r["alias_id"]))
                    touched_scopes.add((str(r["attr_code"]), str(r["scope_key"])))
                conn.execute(
                    f"DELETE FROM pi_item_observations WHERE profile_id = ? AND item_key IN ({ph})",
                    [profile_id, *chunk],
                )

            inserted = 0
            for obs in observations:
                ik = str(obs.get("itemKey") or "").strip()
                ac = str(obs.get("attrCode") or "").strip()
                sk = str(obs.get("scopeKey") or "")
                aid = str(obs.get("aliasId") or "").strip()
                src = str(obs.get("source") or "text")
                if not ik or not ac or not aid:
                    continue
                touched_alias_ids.add(aid)
                touched_scopes.add((ac, sk))
                cur = conn.execute(
                    """
                    INSERT OR REPLACE INTO pi_item_observations (
                        profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (profile_id, ik, ac, sk, aid, src, now),
                )
                if cur.rowcount > 0:
                    inserted += 1

            aid_list = sorted(touched_alias_ids)
            for idx in range(0, len(aid_list), 400):
                chunk = aid_list[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                conn.execute(
                    f"""
                    UPDATE pi_attr_aliases
                    SET hit_count = COALESCE((
                        SELECT COUNT(DISTINCT o.item_key)
                        FROM pi_item_observations o
                        WHERE o.alias_id = pi_attr_aliases.id
                    ), 0),
                    last_hit_at = ?
                    WHERE id IN ({ph})
                    """,
                    [now, *chunk],
                )
        return {"inserted": inserted, "touchedScopes": len(touched_scopes), "touchedAliases": len(touched_alias_ids)}

    def list_alias_observation_counts(
        self,
        *,
        profile_id: str,
        attr_code: str,
        scope_key: str = "",
    ) -> dict[str, int]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT a.raw_alias, COUNT(DISTINCT o.item_key) AS cnt
                FROM pi_attr_aliases a
                LEFT JOIN pi_item_observations o ON o.alias_id = a.id
                WHERE a.profile_id = ? AND a.attr_code = ? AND a.scope_key = ?
                GROUP BY a.id
                """,
                (profile_id, attr_code, scope_key),
            ).fetchall()
        out: dict[str, int] = {}
        for r in rows:
            raw = str(r["raw_alias"] or "").strip()
            if raw:
                out[raw] = out.get(raw, 0) + int(r["cnt"] or 0)
        return out

    # ------------------------------------------------------------------
    # V4 M2 Releases & Materialized Group Totals
    # ------------------------------------------------------------------

    def get_v4_release(self, release_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM pi_v4_release WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "releaseId": row["release_id"],
                "profileId": row["profile_id"],
                "parentReleaseId": row["parent_release_id"],
                "releaseDigest": row["release_digest"],
                "keyEncodingVersion": row["key_encoding_version"],
                "lexiconVersion": row["lexicon_version"],
                "lexiconManifestSha256": row["lexicon_manifest_sha256"],
                "equivalenceTableSha256": row["equivalence_table_sha256"],
                "approvedBatchId": row["approved_batch_id"],
                "snapshot": _json_loads(row["snapshot_json"], {}),
                "createdAt": row["created_at"],
            }

    def list_v4_releases(self, profile_id: str) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM pi_v4_release WHERE profile_id = ? ORDER BY created_at DESC",
                (profile_id,),
            ).fetchall()
            return [
                {
                    "releaseId": r["release_id"],
                    "profileId": r["profile_id"],
                    "parentReleaseId": r["parent_release_id"],
                    "releaseDigest": r["release_digest"],
                    "keyEncodingVersion": r["key_encoding_version"],
                    "lexiconVersion": r["lexicon_version"],
                    "lexiconManifestSha256": r["lexicon_manifest_sha256"],
                    "equivalenceTableSha256": r["equivalence_table_sha256"],
                    "approvedBatchId": r["approved_batch_id"],
                    "createdAt": r["created_at"],
                }
                for r in rows
            ]

    def get_v4_group_totals(
        self,
        profile_id: str,
        *,
        attr_code: str | None = None,
        status: str | None = None,
    ) -> dict[tuple[str, str], int]:
        clauses = ["profile_id = ?"]
        params: list[Any] = [profile_id]
        if attr_code:
            clauses.append("attr_code = ?")
            params.append(attr_code)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = " AND ".join(clauses)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT attr_code, status, group_count FROM pi_v4_group_totals WHERE {where}",
                params,
            ).fetchall()
            return {(str(r["attr_code"]), str(r["status"])): int(r["group_count"]) for r in rows}

    # ------------------------------------------------------------------
    # V4 M2 Maintenance Window & Review Candidates
    # ------------------------------------------------------------------

    @staticmethod
    def _check_profile_maintenance_conn(
        conn: sqlite3.Connection,
        profile_id: str | None,
        *,
        allow_job_id: str | None = None,
    ) -> None:
        """Raise ProfileMaintenanceError if the target profile (or any profile when None) is in maintenance."""
        if profile_id:
            row = conn.execute(
                "SELECT maintenance_job_id FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if row is not None:
                mid = row["maintenance_job_id"]
                if mid and str(mid) != str(allow_job_id or ""):
                    raise ProfileMaintenanceError(profile_id, str(mid))
            return
        row = conn.execute(
            "SELECT id, maintenance_job_id FROM pi_profiles WHERE maintenance_job_id IS NOT NULL LIMIT 1"
        ).fetchone()
        if row is not None:
            mid = str(row["maintenance_job_id"])
            if mid and mid != str(allow_job_id or ""):
                raise ProfileMaintenanceError(str(row["id"]), mid)

    def get_profile_maintenance_state(self, profile_id: str) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, active_release_id, maintenance_job_id FROM pi_profiles WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Profile not found: {profile_id}")
            mjob_id = row["maintenance_job_id"]
            mjob = None
            if mjob_id:
                jrow = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (mjob_id,)).fetchone()
                if jrow is not None:
                    mjob = self._row_to_job(jrow)
            return {
                "profileId": str(row["id"]),
                "activeReleaseId": row["active_release_id"],
                "maintenanceJobId": mjob_id,
                "maintenanceJob": mjob,
            }

    @staticmethod
    def _row_to_review_candidate(row: sqlite3.Row, *, include_samples=True) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "profileId": str(row["profile_id"]),
            "batchId": str(row["batch_id"]),
            "rowVersion": row["row_version"], "queueSection": row["queue_section"],
            "sampleCount": row["sample_count"], "decisionOperatorType": row["decision_operator_type"],
            "spotCheckStatus": row["spot_check_status"], "spotCheckedBy": row["spot_checked_by"],
            "spotCheckedAt": row["spot_checked_at"],
            "attrCode": str(row["attr_code"]),
            "brandScope": str(row["brand_scope"] or ""),
            "normalizedSurface": str(row["normalized_surface"]),
            "rawSurface": str(row["raw_surface"]),
            "candidateKind": str(row["candidate_kind"] or "oov"),
            "distinctItemCount": int(row["distinct_item_count"] or 0),
            **({"representativeSamples": _json_loads(row["representative_samples_json"], [])} if include_samples else {}),
            "suggestedAction": row["suggested_action"],
            "suggestedTargetConceptId": row["suggested_target_concept_id"],
            "suggestedTargetName": row["suggested_target_name"],
            "suggestedRuleKind": str(row["suggested_rule_kind"] or "nickname"),
            "vote9b": _json_loads(row["vote_9b_json"], None) if row["vote_9b_json"] else None,
            "vote4b": _json_loads(row["vote_4b_json"], None) if row["vote_4b_json"] else None,
            "voteStatus": str(row["vote_status"] or "pending"),
            "voteDetail": _json_loads(row["vote_detail_json"], {}),
            "reviewStatus": str(row["review_status"] or "pending"),
            "targetConceptId": row["target_concept_id"],
            "targetCanonicalName": row["target_canonical_name"],
            "ruleKind": row["rule_kind"],
            "applicableCategories": _json_loads(row["applicable_categories_json"], []),
            "allowedFields": _json_loads(row["allowed_fields_json"], []),
            "decisionOperator": row["decision_operator"],
            "decisionReason": row["decision_reason"],
            "decisionIdempotencyKey": row["decision_idempotency_key"],
            "decisionBaseReleaseId": row["decision_base_release_id"],
            "decidedAt": row["decided_at"],
            "decidedReleaseId": row["decided_release_id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_review_candidates(
        self,
        *,
        profile_id: str,
        batch_id: str | None = None,
        attr_code: str | None = None,
        brand_scope: str | None = None,
        vote_status: str | None = None,
        review_status: str | None = "pending",
        candidate_kind: str | None = None,
        queue_section=None, spot_check_status=None, decision_operator_type=None,
        sort_by="distinct_item_count", sort_dir="desc", min_item_count=None, max_item_count=None,
        q="", unpublished_only=False, include_samples=True, allow_during_maintenance=False,
        candidate_id=None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        eff_limit = max(1, min(int(limit), 1000))
        eff_offset = max(0, int(offset))
        clauses = ["profile_id = ?"]
        params: list[Any] = [profile_id]
        if batch_id:
            clauses.append("batch_id = ?")
            params.append(batch_id)
        if attr_code:
            clauses.append("attr_code = ?")
            params.append(attr_code)
        if brand_scope is not None:
            clauses.append("brand_scope = ?")
            params.append(brand_scope)
        if vote_status and vote_status != "all":
            clauses.append("vote_status = ?")
            params.append(vote_status)
        if review_status and review_status != "all":
            clauses.append("review_status = ?")
            params.append(review_status)
        if candidate_kind and candidate_kind != "all":
            clauses.append("candidate_kind = ?")
            params.append(candidate_kind)
        if sort_by not in ("distinct_item_count","attr_code","brand_scope","raw_surface","vote_status","updated_at") or sort_dir.lower() not in ("asc","desc"):
            raise ValueError("invalid_sort")
        for k,val in (("queue_section",queue_section),("spot_check_status",spot_check_status),
                      ("decision_operator_type",decision_operator_type),("id",candidate_id)):
            if val and (val!="all" or k=="id"):
                clauses.append(k+"=?")
                params.append(val)
        for op,val in ((">=",min_item_count),("<=",max_item_count)):
            if val is not None:
                clauses.append("distinct_item_count"+op+"?")
                params.append(val)
        if q:
            clauses.append("""(instr(lower(raw_surface),lower(?)) OR instr(lower(suggested_target_name),lower(?))
                OR instr(lower(normalized_surface),lower(?)) OR instr(lower(target_canonical_name),lower(?)))""")
            params.extend([q]*4)
        if unpublished_only:
            clauses.append("decided_release_id IS NULL")
        where = "WHERE " + " AND ".join(clauses)

        with closing(self._open_readonly_conn()) as conn:
            conn.execute("BEGIN")
            try:
                if not allow_during_maintenance:
                    self._check_profile_maintenance_conn(conn, profile_id)
                total = int(
                    conn.execute(f"SELECT COUNT(*) FROM pi_v4_review_candidate {where}", params).fetchone()[0]
                )
                rows = conn.execute(
                    f"""
                    SELECT * FROM pi_v4_review_candidate
                    {where}
                    ORDER BY {sort_by} {sort_dir}, id ASC
                    LIMIT ? OFFSET ?
                    """,
                    [*params, eff_limit, eff_offset],
                ).fetchall()
                by_vote_rows = conn.execute(
                    f"SELECT vote_status, COUNT(*) AS cnt FROM pi_v4_review_candidate {where} GROUP BY vote_status",
                    params,
                ).fetchall()
                by_review_rows = conn.execute(
                    f"SELECT review_status, COUNT(*) AS cnt FROM pi_v4_review_candidate {where} GROUP BY review_status",
                    params,
                ).fetchall()
            finally:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass

        return {
            "candidates": [self._row_to_review_candidate(r,include_samples=include_samples) for r in rows],
            "total": total,
            "limit": eff_limit,
            "offset": eff_offset,
            "summary": {
                "byVoteStatus": {str(r["vote_status"]): int(r["cnt"]) for r in by_vote_rows},
                "byReviewStatus": {str(r["review_status"]): int(r["cnt"]) for r in by_review_rows},
            },
        }

    def get_review_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM pi_v4_review_candidate WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            return self._row_to_review_candidate(row) if row is not None else None

    # ------------------------------------------------------------------
    # V3 Hybrid Pipeline: Model Search Cache, Upsert & Human Audit Lock
    # ------------------------------------------------------------------

    @property
    def ref_images_dir(self) -> Path:
        d = self.data_dir / "product_intel_ref_imgs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_model_search_cache(self, cache_key: str) -> dict[str, Any] | None:
        clean = (cache_key or "").strip()
        if not clean:
            return None
        with self._borrow_readonly_conn() as conn:
            row = conn.execute(
                "SELECT * FROM pi_model_search_cache WHERE cache_key = ?",
                (clean,),
            ).fetchone()
        if row is None:
            return None
        return {
            "cacheKey": str(row["cache_key"]),
            "normBrand": str(row["norm_brand"]),
            "normModel": str(row["norm_model"]),
            "category": str(row["category"]),
            "evidenceGrade": str(row["evidence_grade"]),
            "verificationNote": str(row["verification_note"]),
            "attributes": _json_loads(row["attributes_json"], {}),
            "sources": _json_loads(row["sources_json"], []),
            "refImages": _json_loads(row["ref_images_json"], []),
            "toolResultCount": int(row["tool_result_count"] or 0),
            "pipelineVersion": str(row["pipeline_version"] or "v3_hybrid"),
            "updatedAt": str(row["updated_at"]),
        }

    def upsert_model_search_cache(
        self,
        *,
        cache_key: str,
        norm_brand: str,
        norm_model: str,
        category: str,
        evidence_grade: str,
        verification_note: str,
        attributes: dict[str, Any],
        sources: list[dict[str, Any]],
        ref_images: list[dict[str, Any]],
        tool_result_count: int = 1,
        pipeline_version: str = "v3_hybrid",
    ) -> None:
        clean = (cache_key or "").strip()
        if not clean:
            return
        now = utc_now_iso()
        # Strip machine-specific localPath so cache stays portable across local/india
        portable_refs = [
            {
                "url": str(r.get("url") or ""),
                "page_url": str(r.get("page_url") or r.get("pageUrl") or ""),
                "domain": str(r.get("domain") or ""),
                "alt": str(r.get("alt") or ""),
                "pickedBy": str(r.get("pickedBy") or "model"),
                "origDim": str(r.get("origDim") or ""),
                "filename": str(r.get("filename") or ""),
            }
            for r in ref_images
            if r.get("filename")
        ]
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_model_search_cache (
                    cache_key, norm_brand, norm_model, category, evidence_grade,
                    verification_note, attributes_json, sources_json, ref_images_json,
                    tool_result_count, pipeline_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    category = excluded.category,
                    evidence_grade = excluded.evidence_grade,
                    verification_note = excluded.verification_note,
                    attributes_json = excluded.attributes_json,
                    sources_json = excluded.sources_json,
                    ref_images_json = excluded.ref_images_json,
                    tool_result_count = excluded.tool_result_count,
                    pipeline_version = excluded.pipeline_version,
                    updated_at = excluded.updated_at
                """,
                (
                    clean,
                    norm_brand,
                    norm_model,
                    category,
                    evidence_grade,
                    verification_note,
                    _json_dumps(attributes),
                    _json_dumps(sources),
                    _json_dumps(portable_refs),
                    int(tool_result_count),
                    pipeline_version,
                    now,
                    now,
                ),
            )

    def upsert_v3_parsed_item(
        self,
        *,
        profile_id: str,
        source_dataset: str,
        source_record_id: str,
        item_key: str,
        input_text: str,
        input_images: list[str],
        bound_fields: dict[str, Any],
        routed_category: str,
        attributes: dict[str, Any],
        v3_audit: dict[str, Any],
        evidence_grade: str,
        review_status: str,
        review_priority: str,
        image_triggered: bool,
        pipeline_version: str = "v3_hybrid",
    ) -> str:
        """Upsert a v3 hybrid parsed item into pi_items while preserving any humanLocked field overrides."""
        now = utc_now_iso()
        content_hash = hashlib.sha256(
            f"{source_dataset}|{source_record_id}|{input_text[:200]}|{pipeline_version}".encode("utf-8")
        ).hexdigest()[:24]

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT id, profile_version, attributes_json, trace_json, review_status, routed_category
                FROM pi_items
                WHERE profile_id = ? AND (item_key = ? OR (source_dataset = ? AND source_record_id = ?))
                LIMIT 1
                """,
                (profile_id, item_key, source_dataset, source_record_id),
            ).fetchone()

            prof_row = conn.execute("SELECT version FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            prof_ver = int(prof_row["version"]) if prof_row else 1

            merged_attrs = dict(attributes)
            merged_audit = json.loads(json.dumps(v3_audit, ensure_ascii=False))
            eff_review_status = review_status
            eff_review_priority = review_priority
            eff_cat = routed_category

            # Preserve humanLocked overrides if item was previously reviewed by a human
            if existing is not None:
                old_trace = _json_loads(existing["trace_json"], {})
                old_v3 = old_trace.get("v3Audit") if isinstance(old_trace, dict) else None
                if isinstance(old_v3, dict) and old_v3.get("humanReview"):
                    locked_map: dict[str, dict[str, Any]] = {}
                    for f in (old_v3.get("auditFields") or []):
                        if isinstance(f, dict) and f.get("humanLocked") and f.get("code"):
                            locked_map[str(f["code"])] = f
                    if locked_map:
                        for f in (merged_audit.get("auditFields") or []):
                            code = str(f.get("code") or "")
                            if code in locked_map:
                                lf = locked_map[code]
                                val = str(lf.get("finalValue") or "")
                                f["finalValue"] = val
                                f["humanLocked"] = True
                                f["auditState"] = "green" if val else "missing"
                                f["sourceBadge"] = "人工定稿"
                                f["statusTag"] = "人工定稿"
                                if code == "category" and val:
                                    eff_cat = val
                                elif val:
                                    merged_attrs[code] = {
                                        "status": "ok",
                                        "value": val,
                                        "rawValue": str(f.get("stage1Value") or val),
                                        "source": "human",
                                    }
                        merged_audit["humanReview"] = old_v3["humanReview"]
                        old_rs = str(existing["review_status"] or "")
                        if old_rs in ("human_approved", "flagged_wrong_photo", "flagged_wrong_code"):
                            eff_review_status = old_rs
                            eff_review_priority = ""
                            merged_audit["reviewStatus"] = old_rs
                            merged_audit["reviewPriority"] = ""

            canon_brand = str((merged_attrs.get("brand") or {}).get("value") or "") if isinstance(merged_attrs.get("brand"), dict) else ""
            trace_payload = {
                "pipelineVersion": pipeline_version,
                "routeMethod": "v3_hybrid",
                "calls": {"calls9bText": 1, "calls9bVisual": int(image_triggered), "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
                "v3Audit": merged_audit,
            }

            if existing is not None:
                iid = str(existing["id"])
                conn.execute(
                    """
                    UPDATE pi_items SET
                        profile_version = ?,
                        item_key = ?,
                        source_dataset = ?,
                        source_record_id = ?,
                        input_text = ?,
                        input_images_json = ?,
                        bound_fields_json = ?,
                        oov_evidences_json = '[]',
                        routed_category = ?,
                        canonical_brand = ?,
                        attributes_json = ?,
                        groups_json = '{}',
                        trace_json = ?,
                        content_hash = ?,
                        image_triggered = ?,
                        status = 'completed',
                        error_message = NULL,
                        review_status = ?,
                        review_priority = ?,
                        evidence_grade = ?,
                        pipeline_version = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        prof_ver,
                        item_key,
                        source_dataset,
                        source_record_id,
                        input_text,
                        _json_dumps(input_images),
                        _json_dumps(bound_fields),
                        eff_cat,
                        canon_brand,
                        _json_dumps(merged_attrs),
                        _json_dumps(trace_payload),
                        content_hash,
                        int(image_triggered),
                        eff_review_status,
                        eff_review_priority,
                        evidence_grade,
                        pipeline_version,
                        now,
                        iid,
                    ),
                )
            else:
                iid = f"item_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO pi_items (
                        id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                        input_text, input_images_json, bound_fields_json, oov_evidences_json,
                        routed_category, canonical_brand, attributes_json, groups_json,
                        discovered_attributes_json, matched_node_path_json, trace_json, content_hash,
                        image_triggered, status, error_message,
                        review_status, review_priority, evidence_grade, pipeline_version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, '{}', '[]', '[]', ?, ?, ?, 'completed', NULL, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        iid,
                        profile_id,
                        prof_ver,
                        item_key,
                        source_dataset,
                        source_record_id,
                        input_text,
                        _json_dumps(input_images),
                        _json_dumps(bound_fields),
                        eff_cat,
                        canon_brand,
                        _json_dumps(merged_attrs),
                        _json_dumps(trace_payload),
                        content_hash,
                        int(image_triggered),
                        eff_review_status,
                        eff_review_priority,
                        evidence_grade,
                        pipeline_version,
                        now,
                        now,
                    ),
                )
        self._notify("item_saved", iid, {"profileId": profile_id, "sourceDataset": source_dataset})
        return iid

    def apply_parsed_item_review(
        self,
        item_id: str,
        *,
        decision: str,
        overrides: dict[str, dict[str, Any]] | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Apply human audit decision & field overrides, locking manually confirmed attributes."""
        dec_map = {
            "approve": "human_approved",
            "flag_wrong_photo": "flagged_wrong_photo",
            "flag_wrong_code": "flagged_wrong_code",
            "reopen": "pending_review",
        }
        if decision not in dec_map:
            raise ValueError(f"Unsupported review decision: {decision}")
        new_status = dec_map[decision]
        now = utc_now_iso()

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM pi_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise KeyError(item_id)

            attrs = _json_loads(row["attributes_json"], {})
            if not isinstance(attrs, dict):
                attrs = {}
            trace = _json_loads(row["trace_json"], {})
            if not isinstance(trace, dict):
                trace = {}
            v3_audit = trace.get("v3Audit")
            if not isinstance(v3_audit, dict):
                v3_audit = {"pipelineVersion": "v3_hybrid", "auditFields": [], "gates": [], "counts": {}}
                trace["v3Audit"] = v3_audit

            audit_fields = list(v3_audit.get("auditFields") or [])
            field_by_code = {str(f.get("code") or ""): f for f in audit_fields if isinstance(f, dict) and f.get("code")}
            routed_cat = str(row["routed_category"] or "")

            clean_overrides = overrides or {}
            applied_overrides: dict[str, Any] = {}
            for code, ov in clean_overrides.items():
                if not isinstance(ov, dict):
                    continue
                val = str(ov.get("value") or "").strip()
                choice = str(ov.get("choice") or "manual").strip()
                applied_overrides[code] = {"value": val, "choice": choice}

                if code == "category" and val:
                    routed_cat = val
                elif val:
                    prev = attrs.get(code) if isinstance(attrs.get(code), dict) else {}
                    attrs[code] = {
                        **prev,
                        "status": "ok",
                        "value": val,
                        "rawValue": str(prev.get("rawValue") or val),
                        "source": "human",
                    }
                else:
                    attrs.pop(code, None)

                f = field_by_code.get(code)
                if f is not None:
                    f["finalValue"] = val
                    f["humanLocked"] = True
                    f["humanChoice"] = choice
                    if decision == "approve":
                        f["auditState"] = "green" if val else "missing"
                        f["sourceBadge"] = "人工定稿"
                        f["statusTag"] = "人工定稿"
                elif val:
                    nf = {
                        "code": code,
                        "label": str(ov.get("label") or code),
                        "auditState": "green",
                        "statusTag": "人工补录",
                        "finalValue": val,
                        "recommendedValue": val,
                        "stage1Value": "",
                        "stage2Value": "",
                        "imageSeen": "",
                        "reason": "",
                        "sourceBadge": "人工定稿",
                        "sourceStage": "human",
                        "humanLocked": True,
                        "humanChoice": choice,
                    }
                    audit_fields.append(nf)
                    field_by_code[code] = nf

            # When approving, convert remaining red/yellow fields to accepted green (preserving original stage1/stage2 history!)
            if decision == "approve":
                for f in audit_fields:
                    if f.get("auditState") in ("red", "yellow"):
                        val = str(f.get("finalValue") or f.get("recommendedValue") or "").strip()
                        f["finalValue"] = val
                        f["humanLocked"] = True
                        f["auditState"] = "green" if val else "missing"
                        f["sourceBadge"] = "人工定稿"
                        f["statusTag"] = "人工已确认"
                        fc = str(f.get("code") or "")
                        if fc == "category" and val:
                            routed_cat = val
                        elif fc and val:
                            prev = attrs.get(fc) if isinstance(attrs.get(fc), dict) else {}
                            attrs[fc] = {**prev, "status": "ok", "value": val, "source": "human"}

            red_c = sum(1 for f in audit_fields if f.get("auditState") == "red")
            yel_c = sum(1 for f in audit_fields if f.get("auditState") == "yellow")
            grn_c = sum(1 for f in audit_fields if f.get("auditState") == "green")
            mis_c = sum(1 for f in audit_fields if f.get("auditState") == "missing")
            v3_audit["auditFields"] = audit_fields
            v3_audit["counts"] = {
                "red": red_c,
                "yellow": yel_c,
                "green": grn_c,
                "missing": mis_c,
                "totalReviewable": red_c + yel_c,
            }
            v3_audit["reviewStatus"] = new_status
            new_prio = "" if decision != "reopen" else "medium"
            v3_audit["reviewPriority"] = new_prio
            v3_audit["humanReview"] = {
                "decision": decision,
                "status": new_status,
                "overrides": applied_overrides,
                "note": note.strip(),
                "reviewedAt": now,
            }

            conn.execute(
                """
                UPDATE pi_items SET
                    routed_category = ?,
                    attributes_json = ?,
                    trace_json = ?,
                    review_status = ?,
                    review_priority = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    routed_cat,
                    _json_dumps(attrs),
                    _json_dumps(trace),
                    new_status,
                    new_prio,
                    now,
                    item_id,
                ),
            )

        self._notify("item_reviewed", item_id, {"decision": decision, "reviewStatus": new_status})
        return {"itemId": item_id, "reviewStatus": new_status, "reviewedAt": now}
