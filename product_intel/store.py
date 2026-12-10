"""Independent SQLite store (`data/product_intel.db`) for the Product Attribute Center.

Tables:
- pi_settings
- pi_profiles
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

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable
import uuid

from geefox_actuator.models.events import utc_now_iso
from product_intel.parsers import normalize_alias_key, slugify_code
from product_intel.schemas import DEFAULT_MODEL_SETTINGS


ChangeCallback = Callable[[str, str, str | None, dict[str, Any] | None], Any]


def _mask_secret(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if len(val) <= 6:
        return "***"
    return f"{val[:3]}***{val[-4:]}"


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
        self._init_schema()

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
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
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
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pi_attributes (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES pi_profiles(id) ON DELETE CASCADE,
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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (profile_id, code)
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
                    created_at TEXT NOT NULL,
                    UNIQUE (profile_id, attr_code, scope_key, normalized_alias)
                );
                CREATE INDEX IF NOT EXISTS idx_pi_aliases_group
                    ON pi_attr_aliases (group_id);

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
                    source_dataset TEXT,
                    source_record_id TEXT,
                    input_text TEXT NOT NULL DEFAULT '',
                    input_images_json TEXT NOT NULL DEFAULT '[]',
                    attributes_json TEXT NOT NULL DEFAULT '{}',
                    groups_json TEXT NOT NULL DEFAULT '{}',
                    discovered_attributes_json TEXT NOT NULL DEFAULT '[]',
                    trace_json TEXT NOT NULL DEFAULT '{}',
                    content_hash TEXT NOT NULL DEFAULT '',
                    image_triggered INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'completed',
                    error_message TEXT,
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
                    cache_hit_count INTEGER NOT NULL DEFAULT 0,
                    image_triggered_count INTEGER NOT NULL DEFAULT 0,
                    dict_hit_count INTEGER NOT NULL DEFAULT 0,
                    llm_group_calls INTEGER NOT NULL DEFAULT 0,
                    new_groups_created INTEGER NOT NULL DEFAULT 0,
                    discoveries_found INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    def get_settings(self, *, include_secrets: bool = False) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT config_json, updated_at FROM pi_settings WHERE id = 'default'").fetchone()
        merged = deepcopy(DEFAULT_MODEL_SETTINGS)
        updated_at = None
        if row is not None:
            saved = _json_loads(row["config_json"], {})
            updated_at = row["updated_at"]
            for section in ("defaultModel", "advancedModel", "embeddingModel", "imageBudget"):
                if isinstance(saved.get(section), dict):
                    merged[section].update(saved[section])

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
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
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
            "groupingMode": row["grouping_mode"],
            "groupingConfig": _json_loads(row["grouping_config_json"], {}),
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
            for attr in self._load_profile_attributes(conn, pid):
                item = dict(attr)
                item["inherited"] = pid != profile_id
                by_code[attr["code"]] = item
        result = list(by_code.values())
        result.sort(key=lambda a: (int(a.get("sortOrder", 0)), str(a.get("code", ""))))
        return result

    def _row_to_profile(self, conn: sqlite3.Connection, row: sqlite3.Row, *, include_attributes: bool = True) -> dict[str, Any]:
        pid = row["id"]
        counts = conn.execute(
            """
            SELECT
                (SELECT count(*) FROM pi_attributes WHERE profile_id = ?) AS own_attr_count,
                (SELECT count(*) FROM pi_attr_groups WHERE profile_id = ? AND status != 'merged') AS group_count,
                (SELECT count(*) FROM pi_attr_groups WHERE profile_id = ? AND status = 'pending') AS pending_group_count,
                (SELECT count(*) FROM pi_discoveries WHERE profile_id = ? AND status = 'open') AS open_discovery_count,
                (SELECT count(*) FROM pi_items WHERE profile_id = ?) AS item_count
            """,
            (pid, pid, pid, pid, pid),
        ).fetchone()
        data: dict[str, Any] = {
            "id": pid,
            "name": row["name"],
            "description": row["description"],
            "parentProfileId": row["parent_profile_id"],
            "discoverUndiscovered": bool(row["discover_undiscovered"]),
            "ignoredDiscoveryKeys": _json_loads(row["ignored_discovery_keys_json"], []),
            "version": int(row["version"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "stats": {
                "ownAttributeCount": int(counts["own_attr_count"]),
                "groupCount": int(counts["group_count"]),
                "pendingGroupCount": int(counts["pending_group_count"]),
                "openDiscoveryCount": int(counts["open_discovery_count"]),
                "itemCount": int(counts["item_count"]),
            },
        }
        if include_attributes:
            data["attributes"] = self._load_profile_attributes(conn, pid)
            data["effectiveAttributes"] = self._effective_attributes(conn, pid)
        return data

    def list_profiles(self, *, include_attributes: bool = True) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM pi_profiles ORDER BY updated_at DESC, created_at DESC").fetchall()
            return [self._row_to_profile(conn, r, include_attributes=include_attributes) for r in rows]

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if row is None:
                raise KeyError(f"Profile not found: {profile_id}")
            return self._row_to_profile(conn, row, include_attributes=True)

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
            cur = conn.execute("DELETE FROM pi_profiles WHERE id = ?", (profile_id,))
            deleted = cur.rowcount > 0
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
            prof = conn.execute("SELECT id FROM pi_profiles WHERE id = ?", (profile_id,)).fetchone()
            if prof is None:
                raise KeyError(f"Profile not found: {profile_id}")

            existing = None
            attr_id = str(data.get("id") or "").strip()
            if attr_id:
                existing = conn.execute(
                    "SELECT * FROM pi_attributes WHERE id = ? AND profile_id = ?",
                    (attr_id, profile_id),
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM pi_attributes WHERE profile_id = ? AND code = ?",
                    (profile_id, code),
                ).fetchone()

            if existing is None:
                new_id = attr_id or f"attr_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO pi_attributes (
                        id, profile_id, code, label, description, extraction_hint,
                        required, multi_value, enabled, sort_order,
                        value_type, parse_config_json, image_policy, image_config_json,
                        grouping_mode, grouping_config_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id,
                        profile_id,
                        code,
                        label,
                        str(data.get("description") or "").strip(),
                        str(data.get("extractionHint") or "").strip(),
                        int(bool(data.get("required", False))),
                        int(bool(data.get("multiValue", False))),
                        int(bool(data.get("enabled", True))),
                        int(data.get("sortOrder", 0)),
                        str(data.get("valueType") or "text"),
                        _json_dumps(data.get("parseConfig") or {}),
                        str(data.get("imagePolicy") or "never"),
                        _json_dumps(data.get("imageConfig") or {}),
                        str(data.get("groupingMode") or "none"),
                        _json_dumps(data.get("groupingConfig") or {}),
                        now,
                        now,
                    ),
                )
                target_id = new_id
            else:
                target_id = existing["id"]
                conn.execute(
                    """
                    UPDATE pi_attributes
                    SET code = ?, label = ?, description = ?, extraction_hint = ?,
                        required = ?, multi_value = ?, enabled = ?, sort_order = ?,
                        value_type = ?, parse_config_json = ?, image_policy = ?, image_config_json = ?,
                        grouping_mode = ?, grouping_config_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        code,
                        label,
                        str(data.get("description") if data.get("description") is not None else existing["description"]).strip(),
                        str(data.get("extractionHint") if data.get("extractionHint") is not None else existing["extraction_hint"]).strip(),
                        int(bool(data["required"])) if "required" in data and data["required"] is not None else int(existing["required"]),
                        int(bool(data["multiValue"])) if "multiValue" in data and data["multiValue"] is not None else int(existing["multi_value"]),
                        int(bool(data["enabled"])) if "enabled" in data and data["enabled"] is not None else int(existing["enabled"]),
                        int(data["sortOrder"]) if "sortOrder" in data and data["sortOrder"] is not None else int(existing["sort_order"]),
                        str(data["valueType"]) if data.get("valueType") else existing["value_type"],
                        _json_dumps(data["parseConfig"]) if data.get("parseConfig") is not None else existing["parse_config_json"],
                        str(data["imagePolicy"]) if data.get("imagePolicy") else existing["image_policy"],
                        _json_dumps(data["imageConfig"]) if data.get("imageConfig") is not None else existing["image_config_json"],
                        str(data["groupingMode"]) if data.get("groupingMode") else existing["grouping_mode"],
                        _json_dumps(data["groupingConfig"]) if data.get("groupingConfig") is not None else existing["grouping_config_json"],
                        now,
                        target_id,
                    ),
                )

            self._bump_profile_version(conn, profile_id, now)
            saved = conn.execute("SELECT * FROM pi_attributes WHERE id = ?", (target_id,)).fetchone()
            result = self._row_to_attribute(saved)
        self._notify("attribute_upserted", target_id, {"profileId": profile_id, "code": code})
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
        merged["id"] = attr_id
        return self.upsert_attribute(profile_id, merged)

    def delete_attribute(self, profile_id: str, attr_id_or_code: str) -> bool:
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "DELETE FROM pi_attributes WHERE profile_id = ? AND (id = ? OR code = ?)",
                (profile_id, attr_id_or_code, attr_id_or_code),
            )
            deleted = cur.rowcount > 0
            if deleted:
                self._bump_profile_version(conn, profile_id, now)
        if deleted:
            self._notify("attribute_deleted", attr_id_or_code, {"profileId": profile_id})
        return deleted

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
                "SELECT * FROM pi_attr_aliases WHERE group_id = ? ORDER BY created_at ASC",
                (gid,),
            ).fetchall()
            item["aliases"] = [
                {
                    "id": a["id"],
                    "groupId": a["group_id"],
                    "rawAlias": a["raw_alias"],
                    "normalizedAlias": a["normalized_alias"],
                    "source": a["source"],
                    "createdAt": a["created_at"],
                }
                for a in alias_rows
            ]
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

    def list_groups(
        self,
        *,
        profile_id: str | None = None,
        attr_code: str | None = None,
        scope_key: str | None = None,
        status: str | None = None,
        query: str = "",
        include_aliases: bool = True,
        include_embeddings: bool = False,
    ) -> list[dict[str, Any]]:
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
        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(g.group_code LIKE ? OR g.canonical_name LIKE ? OR EXISTS ("
                "SELECT 1 FROM pi_attr_aliases a WHERE a.group_id = g.id AND (a.raw_alias LIKE ? OR a.normalized_alias LIKE ?)"
                "))"
            )
            params.extend((like, like, like, like))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT g.* FROM pi_attr_groups g {where} ORDER BY g.attr_code ASC, g.scope_key ASC, g.group_code ASC",
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = self._row_to_group(conn, row, include_aliases=include_aliases)
                if include_embeddings:
                    item["embedding"] = _json_loads(row["embedding_json"], None)
                out.append(item)
            return out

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
                        raw_alias, normalized_alias, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, raw_clean, norm, alias_source, now),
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
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_alias = conn.execute(
                    """
                    SELECT group_id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, attr_code, scope_key, norm),
                ).fetchone()
                if existing_alias is not None:
                    resolved = self._resolve_group_row_conn(conn, existing_alias["group_id"])
                    conn.execute("COMMIT")
                    if resolved is not None:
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
                        raw_alias, normalized_alias, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, raw_value.strip(), norm, alias_source, now),
                )
                canon_norm = normalize_alias_key(canon)
                if canon_norm and canon_norm != norm:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (f"als_{uuid.uuid4().hex[:10]}", profile_id, attr_code, scope_key, gid, canon, canon_norm, alias_source, now),
                    )
                row = conn.execute("SELECT * FROM pi_attr_groups WHERE id = ?", (gid,)).fetchone()
                conn.execute("COMMIT")
                result = self._row_to_group(conn, row, include_aliases=False)
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                # Concurrent insert won the unique alias race -> fetch winner
                winner = conn.execute(
                    """
                    SELECT group_id FROM pi_attr_aliases
                    WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                    """,
                    (profile_id, attr_code, scope_key, norm),
                ).fetchone()
                if winner is None:
                    raise
                resolved = self._resolve_group_row_conn(conn, winner["group_id"])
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
    ) -> dict[str, Any] | None:
        if not normalized_alias:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT group_id FROM pi_attr_aliases
                WHERE profile_id = ? AND attr_code = ? AND scope_key = ? AND normalized_alias = ?
                """,
                (profile_id, attr_code, scope_key, normalized_alias),
            ).fetchone()
            if row is None:
                return None
            resolved = self._resolve_group_row_conn(conn, row["group_id"])
            return self._row_to_group(conn, resolved, include_aliases=False) if resolved else None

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
            if canonical_name is not None:
                norm = normalize_alias_key(next_name)
                if norm:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pi_attr_aliases (
                            id, profile_id, attr_code, scope_key, group_id,
                            raw_alias, normalized_alias, source, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?)
                        """,
                        (f"als_{uuid.uuid4().hex[:10]}", row["profile_id"], row["attr_code"], row["scope_key"], group_id, next_name, norm, now),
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
            target = self._resolve_group_row_conn(conn, target_group_id)
            assert target is not None
            final_target_id = target["id"]
            if target["status"] == "pending":
                conn.execute("UPDATE pi_attr_groups SET status = 'active' WHERE id = ?", (final_target_id,))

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
                            raw_alias, normalized_alias, source, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'merge_redirect', ?)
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
                        ),
                    )
                # Repoint cached value entries
                conn.execute(
                    "UPDATE pi_value_cache SET group_id = ?, updated_at = ? WHERE group_id = ?",
                    (final_target_id, now, src_id),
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
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM pi_attr_groups WHERE id = ?", (group_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._notify("group_deleted", group_id)
        return deleted

    def delete_groups(self, group_ids: list[str]) -> list[str]:
        unique_ids = list(dict.fromkeys(str(gid).strip() for gid in group_ids if str(gid).strip()))
        if not unique_ids:
            return []
        deleted_ids: list[str] = []
        with self._lock, closing(self._connect()) as conn, conn:
            for idx in range(0, len(unique_ids), 400):
                chunk = unique_ids[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id FROM pi_attr_groups WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                found = [str(r["id"]) for r in rows]
                if found:
                    del_ph = ",".join("?" for _ in found)
                    conn.execute(f"DELETE FROM pi_attr_groups WHERE id IN ({del_ph})", found)
                    deleted_ids.extend(found)
        if deleted_ids:
            self._notify("groups_deleted", None, {"deletedIds": deleted_ids, "count": len(deleted_ids)})
        return deleted_ids

    def list_aliases(self, group_id: str) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM pi_attr_aliases WHERE group_id = ? ORDER BY created_at ASC",
                (group_id,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "groupId": r["group_id"],
                    "rawAlias": r["raw_alias"],
                    "normalizedAlias": r["normalized_alias"],
                    "source": r["source"],
                    "createdAt": r["created_at"],
                }
                for r in rows
            ]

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
            resolved = self._resolve_group_row_conn(conn, group_id)
            assert resolved is not None
            try:
                conn.execute(
                    """
                    INSERT INTO pi_attr_aliases (
                        id, profile_id, attr_code, scope_key, group_id,
                        raw_alias, normalized_alias, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Alias '{clean}' already belongs to a group in this scope.") from exc
            row = conn.execute("SELECT * FROM pi_attr_aliases WHERE id = ?", (aid,)).fetchone()
            result = {
                "id": row["id"],
                "groupId": row["group_id"],
                "rawAlias": row["raw_alias"],
                "normalizedAlias": row["normalized_alias"],
                "source": row["source"],
                "createdAt": row["created_at"],
            }
        self._notify("alias_added", aid, {"groupId": group_id})
        return result

    def delete_alias(self, alias_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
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
        with self._lock, closing(self._connect()) as conn:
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
            "trace": _json_loads(row["trace_json"], {}),
            "contentHash": row["content_hash"],
            "imageTriggered": bool(row["image_triggered"]),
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
        source_dataset: str | None = None,
        source_record_id: str | None = None,
        status: str = "completed",
        error_message: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        iid = f"item_{uuid.uuid4().hex[:12]}"
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_items (
                    id, profile_id, profile_version, source_dataset, source_record_id,
                    input_text, input_images_json, attributes_json, groups_json,
                    discovered_attributes_json, trace_json, content_hash, image_triggered,
                    status, error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        with self._lock, closing(self._connect()) as conn:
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
            cur = conn.execute("DELETE FROM pi_dataset_bindings WHERE id = ?", (binding_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._notify("binding_deleted", binding_id)
        return deleted

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "profileId": row["profile_id"],
            "datasetName": row["dataset_name"],
            "ruleId": row["rule_id"],
            "bindingId": row["binding_id"],
            "triggerSource": row["trigger_source"],
            "status": row["status"],
            "total": int(row["total"]),
            "processed": int(row["processed"]),
            "succeeded": int(row["succeeded"]),
            "failed": int(row["failed"]),
            "cacheHitCount": int(row["cache_hit_count"]),
            "imageTriggeredCount": int(row["image_triggered_count"]),
            "dictHitCount": int(row["dict_hit_count"]),
            "llmGroupCalls": int(row["llm_group_calls"]),
            "newGroupsCreated": int(row["new_groups_created"]),
            "discoveriesFound": int(row["discoveries_found"]),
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
    ) -> dict[str, Any]:
        now = utc_now_iso()
        jid = f"pijob_{uuid.uuid4().hex[:10]}"
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO pi_jobs (
                    id, profile_id, dataset_name, rule_id, binding_id, trigger_source,
                    status, total, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (jid, profile_id, dataset_name, rule_id, binding_id, trigger_source, int(total), now),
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
            "cacheHitCount": "cache_hit_count",
            "imageTriggeredCount": "image_triggered_count",
            "dictHitCount": "dict_hit_count",
            "llmGroupCalls": "llm_group_calls",
            "newGroupsCreated": "new_groups_created",
            "discoveriesFound": "discoveries_found",
            "errorMessage": "error_message",
            "startedAt": "started_at",
            "finishedAt": "finished_at",
        }
        sets: list[str] = []
        params: list[Any] = []
        for k, v in fields.items():
            if k in col_map:
                sets.append(f"{col_map[k]} = ?")
                params.append(v)
        if not sets:
            return self.get_job(job_id)
        params.append(job_id)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE pi_jobs SET {', '.join(sets)} WHERE id = ?", params)
            row = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (job_id,)).fetchone()
            result = self._row_to_job(row)
        self._notify("job_updated", job_id, {"status": result["status"]})
        return result

    def list_jobs(self, *, profile_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM pi_jobs {where} ORDER BY created_at DESC LIMIT ?",
                [*params, max(1, min(limit, 200))],
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM pi_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            return self._row_to_job(row)
