"""Executor for Cache Database node (`io.cache`) supporting Redis, Memcached, and built-in SQLite TTL cache."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any

from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.nodes.data_nodes import _extract_item_field, _unwrap_items_if_envelope
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope, _eval_simple_item_key_expr
from geefox_actuator.models.ir import GFlowNode


def _serialize_val(val: Any) -> str:
    if isinstance(val, str):
        return json.dumps({"_t": "s", "v": val}, ensure_ascii=False)
    return json.dumps({"_t": "j", "v": val}, ensure_ascii=False, default=str)


def _deserialize_val(raw: str | None) -> Any:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and set(parsed.keys()) == {"_t", "v"}:
            return parsed["v"]
        return parsed
    except ValueError:
        return raw


def ensure_sqlite_cache_schema(conn: sqlite3.Connection) -> None:
    """Create or upgrade `cache_entries` table so probe & runtime always share all required columns."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache_entries ("
        "k TEXT PRIMARY KEY, "
        "v TEXT NOT NULL, "
        "expires_at REAL, "
        "updated_at REAL NOT NULL DEFAULT 0, "
        "pinned INTEGER NOT NULL DEFAULT 0)"
    )
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(cache_entries)").fetchall()}
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE cache_entries ADD COLUMN updated_at REAL NOT NULL DEFAULT 0")
    if "pinned" not in cols:
        conn.execute("ALTER TABLE cache_entries ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE cache_entries SET pinned = 1 "
            "WHERE pinned = 0 AND expires_at IS NULL AND k LIKE '%:checkpoint:%'"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache_entries(expires_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_evict ON cache_entries(pinned, expires_at, updated_at)")


def _parse_max_entries(raw: Any, *, default: int = 0) -> int:
    """Parse local SQLite cache max_entries: <= 0 means unlimited (no LRU eviction)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return max(0, int(default))
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return max(0, int(default))
    if val <= 0:
        return 0
    return max(100, val)


class _SqliteCacheBackend:
    def __init__(self, db_path: Path, max_entries: int | None = 0) -> None:
        self.db_path = db_path
        self.max_entries = _parse_max_entries(max_entries, default=0)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            ensure_sqlite_cache_schema(conn)

    def _purge_expired_sync(self, conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM cache_entries WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))

    async def get(self, key: str, *, sliding_ttl: int | None = None) -> tuple[bool, Any, float]:
        def _op() -> tuple[bool, Any, float]:
            now = time.time()
            with self._connect() as conn:
                row = conn.execute("SELECT v, expires_at FROM cache_entries WHERE k = ?", (key,)).fetchone()
                if row is None:
                    return False, None, -2.0
                val_raw, exp = row
                if exp is not None and exp <= now:
                    conn.execute("DELETE FROM cache_entries WHERE k = ?", (key,))
                    return False, None, -2.0
                if sliding_ttl is not None:
                    new_exp = None if sliding_ttl <= 0 else (now + sliding_ttl)
                    conn.execute("UPDATE cache_entries SET expires_at = ?, updated_at = ? WHERE k = ?", (new_exp, now, key))
                    exp = new_exp
                rem = -1.0 if exp is None else max(0.0, round(exp - now, 2))
                return True, _deserialize_val(val_raw), rem

        return await asyncio.to_thread(_op)

    async def exists(self, key: str) -> tuple[bool, float]:
        found, _, rem = await self.get(key)
        return found, rem

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: int,
        condition: str = "always",
        *,
        pinned: bool = False,
    ) -> bool:
        def _op() -> bool:
            now = time.time()
            exp = None if ttl_seconds <= 0 else (now + ttl_seconds)
            pin_flag = 1 if (pinned and exp is None) else 0
            serialized = _serialize_val(value)
            with self._connect() as conn:
                self._purge_expired_sync(conn, now)
                row = conn.execute("SELECT 1 FROM cache_entries WHERE k = ?", (key,)).fetchone()
                if condition == "ifAbsent" and row is not None:
                    return False
                if condition == "ifExists" and row is None:
                    return False
                conn.execute(
                    "INSERT INTO cache_entries (k, v, expires_at, updated_at, pinned) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v, expires_at=excluded.expires_at, "
                    "updated_at=excluded.updated_at, pinned=excluded.pinned",
                    (key, serialized, exp, now, pin_flag),
                )
                if self.max_entries > 0:
                    count_row = conn.execute("SELECT COUNT(*) FROM cache_entries WHERE pinned = 0").fetchone()
                    if count_row and count_row[0] > self.max_entries:
                        overflow = count_row[0] - self.max_entries
                        conn.execute(
                            "DELETE FROM cache_entries WHERE k IN ("
                            "SELECT k FROM cache_entries WHERE pinned = 0 "
                            "ORDER BY (expires_at IS NULL) ASC, updated_at ASC LIMIT ?)",
                            (overflow,),
                        )
                return True

        return await asyncio.to_thread(_op)

    async def exists_many(self, keys: list[str]) -> list[bool]:
        if not keys:
            return []

        def _op() -> list[bool]:
            now = time.time()
            with self._connect() as conn:
                self._purge_expired_sync(conn, now)
                placeholders = ",".join("?" for _ in keys)
                rows = conn.execute(f"SELECT k FROM cache_entries WHERE k IN ({placeholders})", keys).fetchall()
                hit = {r[0] for r in rows}
                return [k in hit for k in keys]

        return await asyncio.to_thread(_op)

    async def set_many(self, entries: list[tuple[str, Any, int]], *, if_absent: bool = False) -> list[bool]:
        if not entries:
            return []

        def _op() -> list[bool]:
            now = time.time()
            results: list[bool] = []
            with self._connect() as conn:
                self._purge_expired_sync(conn, now)
                for key, val, ttl in entries:
                    exp = None if ttl <= 0 else (now + ttl)
                    serialized = _serialize_val(val)
                    if if_absent:
                        cur = conn.execute(
                            "INSERT OR IGNORE INTO cache_entries (k, v, expires_at, updated_at) VALUES (?, ?, ?, ?)",
                            (key, serialized, exp, now),
                        )
                        results.append(cur.rowcount > 0)
                    else:
                        conn.execute(
                            "INSERT INTO cache_entries (k, v, expires_at, updated_at) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(k) DO UPDATE SET v=excluded.v, expires_at=excluded.expires_at, updated_at=excluded.updated_at",
                            (key, serialized, exp, now),
                        )
                        results.append(True)
            return results

        return await asyncio.to_thread(_op)

    async def expire(self, key: str, ttl_seconds: int) -> bool:
        def _op() -> bool:
            now = time.time()
            exp = None if ttl_seconds <= 0 else (now + ttl_seconds)
            with self._connect() as conn:
                self._purge_expired_sync(conn, now)
                cur = conn.execute("UPDATE cache_entries SET expires_at = ?, updated_at = ? WHERE k = ?", (exp, now, key))
                return cur.rowcount > 0

        return await asyncio.to_thread(_op)

    async def delete(self, key: str, *, by_prefix: bool = False) -> int:
        def _op() -> int:
            with self._connect() as conn:
                if by_prefix:
                    cur = conn.execute("DELETE FROM cache_entries WHERE k LIKE ? ESCAPE '\\'", (
                        key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                    ))
                else:
                    cur = conn.execute("DELETE FROM cache_entries WHERE k = ?", (key,))
                return max(0, cur.rowcount)

        return await asyncio.to_thread(_op)

    async def delete_many(self, keys: list[str]) -> int:
        cleaned = [str(k) for k in keys if str(k)]
        if not cleaned:
            return 0

        def _op() -> int:
            total = 0
            with self._connect() as conn:
                for start in range(0, len(cleaned), 400):
                    chunk = cleaned[start:start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = conn.execute(f"DELETE FROM cache_entries WHERE k IN ({placeholders})", chunk)
                    total += max(0, int(cur.rowcount or 0))
                return total

        return await asyncio.to_thread(_op)

    async def close(self) -> None:
        return None


class _RedisCacheBackend:
    def __init__(self, values: dict[str, Any]) -> None:
        import redis.asyncio as aioredis  # noqa: PLC0415

        url = str(values.get("connectionUrl") or "").strip()
        if url:
            self.client = aioredis.from_url(url, socket_connect_timeout=5.0, socket_timeout=5.0, decode_responses=True)
        else:
            self.client = aioredis.Redis(
                host=str(values.get("host") or "127.0.0.1").strip(),
                port=int(values.get("port") or 6379),
                db=int(values.get("db") or 0),
                username=str(values.get("username") or "").strip() or None,
                password=str(values.get("password") or "") or None,
                ssl=bool(values.get("tls", False)),
                socket_connect_timeout=5.0,
                socket_timeout=5.0,
                decode_responses=True,
            )

    async def get(self, key: str, *, sliding_ttl: int | None = None) -> tuple[bool, Any, float]:
        if sliding_ttl is not None:
            raw = await self.client.getex(key, ex=sliding_ttl if sliding_ttl > 0 else None, persist=(sliding_ttl <= 0))
        else:
            raw = await self.client.get(key)
        if raw is None:
            return False, None, -2.0
        ttl = await self.client.ttl(key)
        return True, _deserialize_val(raw), float(ttl)

    async def exists(self, key: str) -> tuple[bool, float]:
        hit = bool(await self.client.exists(key))
        ttl = float(await self.client.ttl(key)) if hit else -2.0
        return hit, ttl

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: int,
        condition: str = "always",
        *,
        pinned: bool = False,
    ) -> bool:
        del pinned
        kwargs: dict[str, Any] = {}
        if ttl_seconds > 0:
            kwargs["ex"] = ttl_seconds
        if condition == "ifAbsent":
            kwargs["nx"] = True
        elif condition == "ifExists":
            kwargs["xx"] = True
        res = await self.client.set(key, _serialize_val(value), **kwargs)
        return bool(res)

    async def exists_many(self, keys: list[str]) -> list[bool]:
        if not keys:
            return []
        async with self.client.pipeline(transaction=False) as pipe:
            for k in keys:
                pipe.exists(k)
            results = await pipe.execute()
        return [bool(r) for r in results]

    async def set_many(self, entries: list[tuple[str, Any, int]], *, if_absent: bool = False) -> list[bool]:
        if not entries:
            return []
        async with self.client.pipeline(transaction=False) as pipe:
            for k, val, ttl in entries:
                kwargs: dict[str, Any] = {}
                if ttl > 0:
                    kwargs["ex"] = ttl
                if if_absent:
                    kwargs["nx"] = True
                pipe.set(k, _serialize_val(val), **kwargs)
            results = await pipe.execute()
        return [bool(r) for r in results]

    async def expire(self, key: str, ttl_seconds: int) -> bool:
        if ttl_seconds <= 0:
            return bool(await self.client.persist(key))
        return bool(await self.client.expire(key, ttl_seconds))

    async def delete(self, key: str, *, by_prefix: bool = False) -> int:
        if not by_prefix:
            return int(await self.client.delete(key))
        deleted = 0
        cursor = 0
        while True:
            cursor, batch = await self.client.scan(cursor=cursor, match=f"{key}*", count=200)
            if batch:
                deleted += int(await self.client.delete(*batch))
            if cursor == 0:
                break
        return deleted

    async def delete_many(self, keys: list[str]) -> int:
        cleaned = [str(k) for k in keys if str(k)]
        if not cleaned:
            return 0
        deleted = 0
        for start in range(0, len(cleaned), 500):
            chunk = cleaned[start:start + 500]
            deleted += int(await self.client.delete(*chunk))
        return deleted

    async def close(self) -> None:
        await self.client.aclose()


class _MemcachedCacheBackend:
    """Lightweight async ASCII Memcached driver using Python stdlib sockets."""

    def __init__(self, host: str, port: int = 11211) -> None:
        self.host = host
        self.port = int(port or 11211)

    @staticmethod
    def _encode_ttl(ttl_seconds: int) -> int:
        if ttl_seconds <= 0:
            return 0
        if ttl_seconds > 2592000:
            return int(time.time()) + ttl_seconds
        return ttl_seconds

    @staticmethod
    def _safe_mc_key(key: str) -> str:
        sanitized = key.replace(" ", "_")
        return sanitized if len(sanitized.encode("utf-8")) <= 240 else hashlib.sha256(sanitized.encode("utf-8")).hexdigest()

    async def _connect(self):
        return await asyncio.wait_for(asyncio.open_connection(self.host, self.port), timeout=5.0)

    async def get(self, key: str, *, sliding_ttl: int | None = None) -> tuple[bool, Any, float]:
        mc_key = self._safe_mc_key(key)
        reader, writer = await self._connect()
        try:
            writer.write(f"get {mc_key}\r\n".encode("utf-8"))
            await writer.drain()
            line = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="ignore").strip()
            if not line.startswith("VALUE "):
                return False, None, -2.0
            size = int(line.split()[3])
            data = await asyncio.wait_for(reader.readexactly(size), timeout=5.0)
            await asyncio.wait_for(reader.readexactly(2), timeout=5.0)  # CRLF
            await asyncio.wait_for(reader.readline(), timeout=5.0)  # END
            if sliding_ttl is not None:
                writer.write(f"touch {mc_key} {self._encode_ttl(sliding_ttl)}\r\n".encode("utf-8"))
                await writer.drain()
                await asyncio.wait_for(reader.readline(), timeout=5.0)
            return True, _deserialize_val(data.decode("utf-8", errors="replace")), -1.0
        finally:
            writer.close()
            await writer.wait_closed()

    async def exists(self, key: str) -> tuple[bool, float]:
        found, _, rem = await self.get(key)
        return found, rem

    async def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: int,
        condition: str = "always",
        *,
        pinned: bool = False,
    ) -> bool:
        del pinned
        mc_key = self._safe_mc_key(key)
        cmd = {"ifAbsent": "add", "ifExists": "replace"}.get(condition, "set")
        payload = _serialize_val(value).encode("utf-8")
        reader, writer = await self._connect()
        try:
            header = f"{cmd} {mc_key} 0 {self._encode_ttl(ttl_seconds)} {len(payload)}\r\n".encode("utf-8")
            writer.write(header + payload + b"\r\n")
            await writer.drain()
            reply = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="ignore").strip()
            return reply == "STORED"
        finally:
            writer.close()
            await writer.wait_closed()

    async def exists_many(self, keys: list[str]) -> list[bool]:
        if not keys:
            return []
        mc_keys = [self._safe_mc_key(k) for k in keys]
        reader, writer = await self._connect()
        try:
            writer.write(f"get {' '.join(mc_keys)}\r\n".encode("utf-8"))
            await writer.drain()
            found: set[str] = set()
            while True:
                line = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="ignore").strip()
                if not line or line == "END":
                    break
                if line.startswith("VALUE "):
                    parts = line.split()
                    found.add(parts[1])
                    size = int(parts[3])
                    await asyncio.wait_for(reader.readexactly(size + 2), timeout=5.0)
            return [mk in found for mk in mc_keys]
        finally:
            writer.close()
            await writer.wait_closed()

    async def set_many(self, entries: list[tuple[str, Any, int]], *, if_absent: bool = False) -> list[bool]:
        return [
            await self.set(k, val, ttl, condition="ifAbsent" if if_absent else "always")
            for k, val, ttl in entries
        ]

    async def expire(self, key: str, ttl_seconds: int) -> bool:
        mc_key = self._safe_mc_key(key)
        reader, writer = await self._connect()
        try:
            writer.write(f"touch {mc_key} {self._encode_ttl(ttl_seconds)}\r\n".encode("utf-8"))
            await writer.drain()
            reply = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="ignore").strip()
            return reply == "TOUCHED"
        finally:
            writer.close()
            await writer.wait_closed()

    async def delete(self, key: str, *, by_prefix: bool = False) -> int:
        if by_prefix:
            raise ValueError("Memcached 驱动不支持按前缀扫描删除，请改用单键删除或使用 Redis / 本地 SQLite 缓存。")
        mc_key = self._safe_mc_key(key)
        reader, writer = await self._connect()
        try:
            writer.write(f"delete {mc_key}\r\n".encode("utf-8"))
            await writer.drain()
            reply = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", errors="ignore").strip()
            return 1 if reply == "DELETED" else 0
        finally:
            writer.close()
            await writer.wait_closed()

    async def delete_many(self, keys: list[str]) -> int:
        deleted = 0
        for key in keys:
            if key:
                deleted += await self.delete(key, by_prefix=False)
        return deleted

    async def close(self) -> None:
        return None


def _build_cache_key(prefix: str, namespace: str, raw_key: Any, *, hash_key: bool) -> str:
    clean_prefix = (prefix or "geefox").strip().strip(":")
    clean_ns = (namespace or "default").strip().strip(":")
    key_str = str(raw_key or "").strip()
    if not key_str:
        raise ValueError("缓存键 Key 不能为空。")
    suffix = hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:32] if hash_key else key_str
    return f"{clean_prefix}:{clean_ns}:{suffix}"


def _resolve_ttl_seconds(raw_ttl: Any, default_ttl: int) -> int:
    if raw_ttl is None or (isinstance(raw_ttl, str) and not raw_ttl.strip()):
        return max(0, int(default_ttl))
    return max(0, int(float(raw_ttl)))


def _resolve_item_key(item: Any, expr: str, scope: ExecutionScope) -> str:
    clean_expr = (expr or "url").strip()
    if "{{" in clean_expr or "${" in clean_expr:
        item_scope = scope.fork({"item": item, "$item": item})
        resolved = resolve_value(clean_expr, item_scope)
        return str(resolved or "").strip()
    if clean_expr.startswith("item."):
        clean_expr = clean_expr[5:]
    val = _extract_item_field(item, clean_expr)
    return str(val or "").strip()


def _is_watermark_greater(new_val: Any, old_val: Any) -> bool:
    """Return True only when new_val is non-empty and strictly greater than old_val."""
    if new_val is None or isinstance(new_val, (bool, dict, list)):
        return False
    new_str = str(new_val).strip()
    if not new_str:
        return False
    if old_val is None or isinstance(old_val, (bool, dict, list)):
        return True
    old_str = str(old_val).strip()
    if not old_str:
        return True
    try:
        return float(new_str) > float(old_str)
    except ValueError:
        return new_str > old_str


def _open_cache_backend(
    node_manager: Any,
    profile_id: str = "",
    *,
    scope: ExecutionScope | None = None,
) -> tuple[dict[str, Any], Any]:
    prof = node_manager.resolve_profile("builtin.cache", str(profile_id or "").strip())
    pvals = prof["values"]
    driver = str(pvals.get("driver") or "sqlite_local")
    scope_vars = scope.to_eval_dict() if scope is not None else {}
    is_dry_run = bool(
        scope is not None and (getattr(scope, "is_dry_run", False) or scope_vars.get("$dryRun"))
    )

    if is_dry_run:
        run_id = str(scope_vars.get("$runId") or "dryrun").strip() or "dryrun"
        cache_dir = node_manager.root.parent / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        tracked = getattr(scope.state_store, "_dryrun_cache_files", None)
        if tracked is None:
            tracked = set()
            setattr(scope.state_store, "_dryrun_cache_files", tracked)
        if driver == "sqlite_local":
            db_name = str(pvals.get("dbName") or "cache.db").strip()
            db_path = cache_dir / Path(db_name).name
            dry_path = cache_dir / f".dryrun_{run_id}_{db_path.name}"
            if not dry_path.exists() and db_path.exists():
                with sqlite3.connect(db_path, timeout=10.0) as src_conn, sqlite3.connect(dry_path, timeout=10.0) as dst_conn:
                    src_conn.backup(dst_conn)
            tracked.add(dry_path)
            backend: Any = _SqliteCacheBackend(dry_path, max_entries=_parse_max_entries(pvals.get("maxEntries"), default=0))
            setattr(backend, "_dryrun_isolated_from", None)
            return prof, backend
        # External cache backends (redis / memcached / etc.) are NEVER touched during dry-run:
        # route reads/writes to an ephemeral per-run SQLite cache file instead.
        safe_pid = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in str(prof.get("id") or "default"))
        dry_path = cache_dir / f".dryrun_{run_id}_{driver}_{safe_pid}.db"
        tracked.add(dry_path)
        backend = _SqliteCacheBackend(dry_path, max_entries=_parse_max_entries(pvals.get("maxEntries"), default=0))
        setattr(backend, "_dryrun_isolated_from", driver)
        return prof, backend

    if driver == "sqlite_local":
        db_name = str(pvals.get("dbName") or "cache.db").strip()
        db_path = node_manager.root.parent / "cache" / Path(db_name).name
        backend = _SqliteCacheBackend(db_path, max_entries=_parse_max_entries(pvals.get("maxEntries"), default=0))
    elif driver == "redis":
        backend = _RedisCacheBackend(pvals)
    elif driver == "memcached":
        backend = _MemcachedCacheBackend(str(pvals.get("host") or "127.0.0.1"), int(pvals.get("port") or 11211))
    else:
        raise ValueError(f"不支持的缓存驱动：{driver}")
    return prof, backend


async def exec_io_cache(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取缓存数据库配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof, backend = _open_cache_backend(node_manager, profile_id, scope=scope)
    pvals = prof["values"]
    resolved_profile_id = str(prof.get("id") or profile_id or "")
    resolved_profile_name = str(prof.get("name") or "")

    driver = str(pvals.get("driver") or "sqlite_local")
    prefix = str(pvals.get("keyPrefix") or "geefox")
    default_ttl = int(pvals.get("defaultTtlSeconds") if pvals.get("defaultTtlSeconds") is not None else 604800)

    op = str(resolve_value(cfg.get("operation", "filterNew"), scope) or "filterNew")
    namespace = str(resolve_value(cfg.get("namespace", "default"), scope) or "default").strip() or "default"
    hash_key = bool(resolve_value(cfg.get("hashKey", True), scope))
    ttl_seconds = _resolve_ttl_seconds(resolve_value(cfg.get("ttlSeconds", ""), scope), default_ttl)

    out: dict[str, Any] = {
        "exists": False,
        "found": False,
        "value": None,
        "written": False,
        "updated": False,
        "ttlRemaining": -2,
        "key": "",
        "freshItems": [],
        "cachedItems": [],
        "freshCount": 0,
        "cachedCount": 0,
        "writtenCount": 0,
        "skippedCount": 0,
        "deletedCount": 0,
        "keysChecked": 0,
    }

    isolated_from = getattr(backend, "_dryrun_isolated_from", None)
    if isolated_from:
        out["dryRunSimulated"] = True
        out["blockedSideEffect"] = f"cache_{isolated_from}"
        out["dryRunIsolatedBackend"] = isolated_from

    try:
        if op in ("filterNew", "checkNew"):
            raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
            items_list = list(raw_items) if isinstance(raw_items, (list, tuple)) else ([] if raw_items is None else [raw_items])
            key_expr = str(resolve_value(cfg.get("itemKeyExpr", "url"), scope) or "url")
            write_mode = "none" if op == "checkNew" else str(resolve_value(cfg.get("writeMode", "none"), scope) or "none")
            if cfg.get("commitOnFilter") is not None and not bool(resolve_value(cfg.get("commitOnFilter"), scope)):
                write_mode = "none"
            val_expr = cfg.get("itemValueExpr")

            keyed_items: list[tuple[str, str, Any]] = []
            for item in items_list:
                rk = _resolve_item_key(item, key_expr, scope)
                if not rk:
                    continue
                phys_key = _build_cache_key(prefix, namespace, rk, hash_key=hash_key)
                keyed_items.append((phys_key, rk, item))

            keys = [k for k, _, _ in keyed_items]
            out["keysChecked"] = len(keys)
            if not keys:
                return out

            def _item_payload(item: Any) -> Any:
                if val_expr is None or val_expr == "":
                    return item
                return resolve_value(val_expr, scope.fork({"item": item, "$item": item}))

            if write_mode == "claimNx":
                claimed = await backend.set_many(
                    [(k, _item_payload(item), ttl_seconds) for k, _, item in keyed_items],
                    if_absent=True,
                )
                fresh = [item for (_, _, item), ok in zip(keyed_items, claimed) if ok]
                cached = [item for (_, _, item), ok in zip(keyed_items, claimed) if not ok]
                for (phys_key, rk, _), ok in zip(keyed_items, claimed):
                    if ok:
                        scope.state_store.record_cache_write(
                            profile_id=resolved_profile_id,
                            profile_name=resolved_profile_name,
                            driver=driver,
                            namespace=namespace,
                            key=phys_key,
                            raw_key=rk,
                            item_key_expr=key_expr,
                            node_id=node.id,
                        )
                out["writtenCount"] = len(fresh)
                out["skippedCount"] = len(cached)
            else:
                hits = await backend.exists_many(keys)
                fresh = [item for (_, _, item), hit in zip(keyed_items, hits) if not hit]
                cached = [item for (_, _, item), hit in zip(keyed_items, hits) if hit]
                if write_mode == "markImmediately" and fresh:
                    fresh_keyed = [
                        (k, rk, item)
                        for (k, rk, item), hit in zip(keyed_items, hits)
                        if not hit
                    ]
                    fresh_entries = [
                        (k, _item_payload(item), ttl_seconds)
                        for k, _, item in fresh_keyed
                    ]
                    written_flags = await backend.set_many(fresh_entries, if_absent=False)
                    for (phys_key, rk, _), w in zip(fresh_keyed, written_flags):
                        if w:
                            scope.state_store.record_cache_write(
                                profile_id=resolved_profile_id,
                                profile_name=resolved_profile_name,
                                driver=driver,
                                namespace=namespace,
                                key=phys_key,
                                raw_key=rk,
                                item_key_expr=key_expr,
                                node_id=node.id,
                            )
                    out["writtenCount"] = sum(1 for w in written_flags if w)
                    out["skippedCount"] = len(cached)
                else:
                    out["skippedCount"] = len(cached)

            out["freshItems"] = fresh
            out["cachedItems"] = cached
            out["freshCount"] = len(fresh)
            out["cachedCount"] = len(cached)
            return out

        if op in ("setBatch", "commitKeys"):
            raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
            items_list = list(raw_items) if isinstance(raw_items, (list, tuple)) else ([] if raw_items is None else [raw_items])
            key_expr = str(resolve_value(cfg.get("itemKeyExpr", "url"), scope) or "url")
            val_expr = cfg.get("itemValueExpr")
            condition = str(resolve_value(cfg.get("condition", "always"), scope) or "always")
            entries: list[tuple[str, Any, int]] = []
            raw_keys: list[str] = []
            for item in items_list:
                rk = _resolve_item_key(item, key_expr, scope)
                if not rk:
                    continue
                phys_key = _build_cache_key(prefix, namespace, rk, hash_key=hash_key)
                payload = item if (val_expr is None or val_expr == "") else resolve_value(val_expr, scope.fork({"item": item, "$item": item}))
                entries.append((phys_key, payload, ttl_seconds))
                raw_keys.append(rk)
            flags = await backend.set_many(entries, if_absent=(condition == "ifAbsent"))
            for (phys_key, _, _), rk, flag in zip(entries, raw_keys, flags):
                if flag or condition == "ifAbsent":
                    scope.state_store.record_cache_write(
                        profile_id=resolved_profile_id,
                        profile_name=resolved_profile_name,
                        driver=driver,
                        namespace=namespace,
                        key=phys_key,
                        raw_key=rk,
                        item_key_expr=key_expr,
                        node_id=node.id,
                    )
            written_cnt = sum(1 for f in flags if f)
            out["writtenCount"] = written_cnt
            out["skippedCount"] = len(entries) - written_cnt
            out["keysChecked"] = len(entries)
            return out

        raw_key = resolve_value(cfg.get("key", ""), scope)
        delete_by_prefix = bool(resolve_value(cfg.get("deleteByPrefix", False), scope))
        if op == "delete" and delete_by_prefix:
            clean_prefix = (prefix or "geefox").strip().strip(":")
            suffix = str(raw_key or "").strip()
            target_prefix = f"{clean_prefix}:{namespace}:{suffix}" if suffix else f"{clean_prefix}:{namespace}:"
            out["key"] = target_prefix
            out["deletedCount"] = await backend.delete(target_prefix, by_prefix=True)
            scope.state_store.remove_cache_writes(
                profile_id=resolved_profile_id,
                key=target_prefix,
                by_prefix=True,
            )
            return out

        phys_key = _build_cache_key(prefix, namespace, raw_key, hash_key=hash_key)
        out["key"] = phys_key

        if op == "exists":
            hit, rem = await backend.exists(phys_key)
            out["exists"] = hit
            out["ttlRemaining"] = rem
            return out

        if op == "get":
            sliding = ttl_seconds if bool(resolve_value(cfg.get("slidingTtl", False), scope)) else None
            found, val, rem = await backend.get(phys_key, sliding_ttl=sliding)
            out["found"] = found
            out["exists"] = found
            out["ttlRemaining"] = rem
            out["value"] = val if found else resolve_value(cfg.get("defaultValue"), scope)
            return out

        if op == "advanceWatermark":
            candidate = resolve_value(cfg.get("value"), scope)
            found, existing_val, rem = await backend.get(phys_key)
            out["found"] = found
            out["exists"] = found
            out["previousValue"] = existing_val if found else None
            if _is_watermark_greater(candidate, existing_val if found else None):
                written = await backend.set(phys_key, candidate, ttl_seconds, condition="always")
                out["written"] = written
                out["updated"] = written
                out["advanced"] = written
                out["exists"] = True if written else found
                out["value"] = candidate if written else existing_val
            else:
                out["written"] = False
                out["updated"] = False
                out["advanced"] = False
                out["value"] = existing_val if found else None
                out["ttlRemaining"] = rem
            return out

        if op == "set":
            val = resolve_value(cfg.get("value"), scope)
            cond = str(resolve_value(cfg.get("condition", "always"), scope) or "always")
            written = await backend.set(phys_key, val, ttl_seconds, condition=cond)
            if written or cond == "ifAbsent":
                scope.state_store.record_cache_write(
                    profile_id=resolved_profile_id,
                    profile_name=resolved_profile_name,
                    driver=driver,
                    namespace=namespace,
                    key=phys_key,
                    raw_key=str(raw_key or "").strip(),
                    item_key_expr="",
                    node_id=node.id,
                )
            out["written"] = written
            out["value"] = val if written else None
            return out

        if op == "expire":
            updated = await backend.expire(phys_key, ttl_seconds)
            out["updated"] = updated
            return out

        if op == "delete":
            deleted = await backend.delete(phys_key, by_prefix=False)
            scope.state_store.remove_cache_writes(
                profile_id=resolved_profile_id,
                key=phys_key,
                by_prefix=False,
            )
            out["deletedCount"] = deleted
            return out

        raise ValueError(f"不支持的缓存操作：{op}")
    finally:
        await backend.close()


def derive_cache_refs_from_workflow(
    workflow: dict[str, Any] | None,
    payload: Any,
    node_manager: Any,
) -> list[dict[str, Any]]:
    """Best-effort derivation of associated cache keys from a rule's `io.cache` nodes for legacy records."""
    if not isinstance(workflow, dict) or payload is None or node_manager is None:
        return []
    nodes = workflow.get("nodes")
    if not isinstance(nodes, list):
        return []
    refs: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for node in nodes:
        if not isinstance(node, dict) or node.get("disabled") or node.get("type") != "io.cache":
            continue
        cfg = node.get("config") or {}
        if not isinstance(cfg, dict):
            continue
        op = str(cfg.get("operation") or "filterNew").strip()
        write_mode = str(cfg.get("writeMode") or "none").strip()
        if not (op in ("setBatch", "commitKeys") or (op == "filterNew" and write_mode in ("claimNx", "markImmediately"))):
            continue
        raw_profile_id = str(cfg.get("profileId") or "").strip()
        namespace = str(cfg.get("namespace") or "default").strip() or "default"
        if "{{" in raw_profile_id or "${" in raw_profile_id or "{{" in namespace or "${" in namespace:
            continue
        key_expr = str(cfg.get("itemKeyExpr") or "url").strip() or "url"
        raw_key = _eval_simple_item_key_expr(payload, key_expr)
        if not raw_key:
            continue
        try:
            prof = node_manager.resolve_profile("builtin.cache", raw_profile_id)
        except Exception:
            continue
        pvals = prof.get("values") or {}
        prefix = str(pvals.get("keyPrefix") or "geefox")
        hash_key = bool(cfg.get("hashKey", True))
        try:
            phys_key = _build_cache_key(prefix, namespace, raw_key, hash_key=hash_key)
        except ValueError:
            continue
        resolved_pid = str(prof.get("id") or raw_profile_id)
        pair = (resolved_pid, phys_key)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        refs.append(
            {
                "profileId": resolved_pid,
                "profileName": str(prof.get("name") or ""),
                "driver": str(pvals.get("driver") or "sqlite_local"),
                "namespace": namespace,
                "key": phys_key,
                "rawKey": raw_key[:512],
                "nodeId": str(node.get("id") or ""),
            }
        )
    return refs


async def delete_cache_refs(node_manager: Any, refs: list[dict[str, Any]]) -> dict[str, Any]:
    """Delete a list of `{profileId, key}` cache references across any configured cache backends."""
    if node_manager is None or not refs:
        return {"attempted": 0, "deleted": 0, "errors": []}
    grouped: dict[str, list[str]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        pid = str(ref.get("profileId") or "").strip()
        key = str(ref.get("key") or "").strip()
        if not key:
            continue
        pair = (pid, key)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        grouped.setdefault(pid, []).append(key)

    total_attempted = len(seen_pairs)
    total_deleted = 0
    errors: list[str] = []
    for pid, keys in grouped.items():
        backend = None
        try:
            _, backend = _open_cache_backend(node_manager, pid)
            total_deleted += int(await backend.delete_many(keys))
        except Exception as exc:
            errors.append(f"{pid or '默认配置'}: {exc}")
        finally:
            if backend is not None:
                try:
                    await backend.close()
                except Exception:
                    pass
    return {"attempted": total_attempted, "deleted": total_deleted, "errors": errors}
