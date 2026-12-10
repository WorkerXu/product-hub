"""Multi-engine database adapter (SQLite, MySQL, PostgreSQL) and storage config manager."""

from __future__ import annotations

from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import ssl
import time
from typing import Any

log = logging.getLogger(__name__)

VALID_STORAGE_ENGINES = ("sqlite", "mysql", "postgresql")
_TABLE_PREFIX_RE = re.compile(r"^[a-zA-Z0-9_]{0,24}$")
_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

DEFAULT_STORAGE_PORTS: dict[str, int] = {
    "sqlite": 0,
    "mysql": 3306,
    "postgresql": 5432,
}

DEFAULT_STORAGE_CONFIG: dict[str, Any] = {
    "engine": "sqlite",
    "host": "127.0.0.1",
    "port": 3306,
    "database": "geefox",
    "username": "",
    "password": "",
    "ssl": False,
    "tablePrefix": "",
}


def storage_config_path(data_dir: Path) -> Path:
    return Path(data_dir).resolve() / "storage-config.json"


def normalize_storage_config(
    raw: dict[str, Any] | None,
    *,
    fallback_password: str = "",
) -> dict[str, Any]:
    src = dict(raw or {})
    engine = str(src.get("engine") or "sqlite").strip().lower()
    if engine == "pg":
        engine = "postgresql"
    if engine not in VALID_STORAGE_ENGINES:
        raise ValueError(f"不支持的存储引擎：{engine}（仅支持 sqlite、mysql、postgresql）。")

    if engine == "sqlite":
        prefix = str(src.get("tablePrefix") or "").strip()
        if not _TABLE_PREFIX_RE.match(prefix):
            raise ValueError("表前缀仅允许字母、数字和下划线，且不超过 24 个字符。")
        return {
            "engine": "sqlite",
            "host": str(src.get("host") or "127.0.0.1").strip() or "127.0.0.1",
            "port": int(src.get("port") or 3306),
            "database": str(src.get("database") or "geefox").strip() or "geefox",
            "username": str(src.get("username") or "").strip(),
            "password": "",
            "ssl": bool(src.get("ssl", False)),
            "tablePrefix": prefix,
        }

    host = str(src.get("host") or "").strip()
    if not host:
        raise ValueError("远程数据库主机地址不能为空。")

    default_port = DEFAULT_STORAGE_PORTS[engine]
    raw_port = src.get("port", default_port)
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError("数据库端口必须为 1–65535 的整数。") from exc
    if port < 1 or port > 65535:
        raise ValueError("数据库端口范围应为 1–65535。")

    database = str(src.get("database") or "").strip()
    if not database:
        raise ValueError("数据库名称不能为空。")

    username = str(src.get("username") or "").strip()
    if not username:
        raise ValueError("数据库用户名不能为空。")

    clear_pw = bool(src.get("clearPassword"))
    if clear_pw:
        password = ""
    elif "password" in src and src.get("password") not in (None, ""):
        password = str(src["password"])
    else:
        password = fallback_password

    prefix = str(src.get("tablePrefix") or "").strip()
    if not _TABLE_PREFIX_RE.match(prefix):
        raise ValueError("表前缀仅允许字母、数字和下划线，且不超过 24 个字符。")

    return {
        "engine": engine,
        "host": host,
        "port": port,
        "database": database,
        "username": username,
        "password": password,
        "ssl": bool(src.get("ssl", False)),
        "tablePrefix": prefix,
    }


def load_storage_config(data_dir: Path) -> dict[str, Any]:
    path = storage_config_path(data_dir)
    if not path.exists():
        return dict(DEFAULT_STORAGE_CONFIG)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return normalize_storage_config(raw)
    except Exception as exc:
        raise RuntimeError(
            f"无法解析已存在的存储配置文件 {path}：{exc}（已拒绝静默回退至本地 SQLite）。"
        ) from exc


def save_storage_config(data_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    existing = load_storage_config(data_dir)
    normalized = normalize_storage_config(
        config,
        fallback_password=existing.get("password", "")
        if config.get("engine") == existing.get("engine")
        and config.get("host", existing.get("host")) == existing.get("host")
        and config.get("username", existing.get("username")) == existing.get("username")
        else "",
    )
    path = storage_config_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return normalized


def describe_storage_engine(config: dict[str, Any]) -> str:
    engine = str(config.get("engine") or "sqlite")
    if engine == "sqlite":
        return "本地 SQLite"
    label = "MySQL" if engine == "mysql" else "PostgreSQL"
    host = config.get("host") or "127.0.0.1"
    port = config.get("port") or DEFAULT_STORAGE_PORTS.get(engine, 3306)
    db = config.get("database") or "geefox"
    return f"{label} · {host}:{port}/{db}"


def mask_storage_config(config: dict[str, Any]) -> dict[str, Any]:
    pw = str(config.get("password") or "")
    out = {
        "engine": config.get("engine") or "sqlite",
        "host": config.get("host") or "127.0.0.1",
        "port": int(config.get("port") or DEFAULT_STORAGE_PORTS.get(str(config.get("engine") or "mysql"), 3306)),
        "database": config.get("database") or "geefox",
        "username": config.get("username") or "",
        "hasPassword": bool(pw),
        "passwordMasked": "••••••" if pw else "",
        "ssl": bool(config.get("ssl", False)),
        "tablePrefix": str(config.get("tablePrefix") or ""),
        "summary": describe_storage_engine(config),
    }
    return out


def translate_placeholders(sql: str, engine: str) -> str:
    """Convert SQLite-style `?` placeholders outside single quotes to `%s` and escape literal `%` for MySQL/PostgreSQL.

    - MySQL (PyMySQL): Python `%`-formatting runs across the entire SQL string (including inside single quotes),
      so every literal `%` (both inside and outside single quotes) is escaped to `%%` while preserving existing `%%`.
    - PostgreSQL (pg8000 format style): `%` inside single quotes is copied verbatim by pg8000, while `%` outside
      single quotes must be escaped to `%%` (preserving existing `%%`).
    """
    if engine == "sqlite":
        return sql
    if "?" not in sql and "%" not in sql:
        return sql
    out: list[str] = []
    in_single = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%" and (engine == "mysql" or not in_single):
            if i + 1 < n and sql[i + 1] == "%":
                out.append("%%")
                i += 2
                continue
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _normalize_db_scalar(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value.is_finite() and value == value.to_integral_value():
            return int(value)
        return float(value)
    return value


class DBRow:
    """sqlite3.Row-compatible mapping supporting string keys, integer indices, `tuple(row)`, and `dict(row)`."""

    __slots__ = ("_cols", "_vals", "_map", "_lower")

    def __init__(self, columns: list[str], values: tuple[Any, ...] | list[Any]) -> None:
        self._cols = columns
        self._vals = tuple(_normalize_db_scalar(v) for v in values)
        self._map = dict(zip(columns, self._vals))
        self._lower = {str(c).lower(): v for c, v in zip(columns, self._vals)}

    def __getitem__(self, key: str | int | slice) -> Any:
        if isinstance(key, str):
            if key in self._map:
                return self._map[key]
            return self._lower[key.lower()]
        return self._vals[key]

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._map:
            return self._map[key]
        return self._lower.get(key.lower(), default)

    def keys(self) -> list[str]:
        return list(self._cols)

    def __iter__(self):
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self._map or key.lower() in self._lower)

    def __repr__(self) -> str:
        return f"DBRow({self._map!r})"


class DBCursor:
    """Unified DB cursor returning sqlite3.Row or DBRow."""

    def __init__(self, raw_cursor: Any, *, engine: str) -> None:
        self._cur = raw_cursor
        self._engine = engine

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cur, "rowcount", 0) or 0)

    def _wrap(self, row: Any) -> Any:
        if row is None or self._engine == "sqlite":
            return row
        desc = getattr(self._cur, "description", None) or []
        cols = [str(col[0]) for col in desc]
        return DBRow(cols, row)

    def fetchone(self) -> Any:
        return self._wrap(self._cur.fetchone())

    def fetchall(self) -> list[Any]:
        rows = self._cur.fetchall()
        if self._engine == "sqlite":
            return list(rows)
        desc = getattr(self._cur, "description", None) or []
        cols = [str(col[0]) for col in desc]
        return [DBRow(cols, r) for r in rows]

    def __iter__(self):
        return iter(self.fetchall())


class DBConnection:
    """Unified transaction + query connection wrapper across sqlite3, pymysql, and pg8000."""

    def __init__(self, raw_conn: Any, *, engine: str) -> None:
        self._conn = raw_conn
        self.engine = engine

    def __enter__(self) -> DBConnection:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is None:
            self._conn.commit()
        else:
            try:
                self._conn.rollback()
            except Exception:
                log.warning("DBConnection rollback failed during exception handling", exc_info=True)
        return False

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def begin_immediate(self) -> None:
        if self.engine == "sqlite":
            self._conn.execute("BEGIN IMMEDIATE")

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> DBCursor:
        clean_sql = translate_placeholders(sql, self.engine)
        if self.engine == "sqlite":
            cur = self._conn.execute(clean_sql, tuple(params))
            return DBCursor(cur, engine="sqlite")
        cur = self._conn.cursor()
        cur.execute(clean_sql, tuple(params))
        return DBCursor(cur, engine=self.engine)

    def executemany(self, sql: str, seq_of_params: list[tuple[Any, ...]] | tuple[tuple[Any, ...], ...]) -> DBCursor:
        if not seq_of_params:
            return DBCursor(_EmptyCursor(), engine=self.engine)
        clean_sql = translate_placeholders(sql, self.engine)
        if self.engine == "sqlite":
            cur = self._conn.executemany(clean_sql, seq_of_params)
            return DBCursor(cur, engine="sqlite")
        cur = self._conn.cursor()
        cur.executemany(clean_sql, seq_of_params)
        return DBCursor(cur, engine=self.engine)


class _EmptyCursor:
    rowcount = 0
    description: list[Any] = []

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _open_remote_connection(config: dict[str, Any], *, timeout_sec: int = 8) -> Any:
    engine = config["engine"]
    if engine == "mysql":
        import pymysql

        kwargs: dict[str, Any] = {
            "host": config["host"],
            "port": int(config["port"]),
            "user": config["username"],
            "password": config.get("password") or "",
            "database": config["database"],
            "charset": "utf8mb4",
            "connect_timeout": timeout_sec,
            "read_timeout": max(timeout_sec, 15),
            "write_timeout": max(timeout_sec, 15),
            "autocommit": False,
        }
        if config.get("ssl"):
            kwargs["ssl"] = ssl.create_default_context()
        return pymysql.connect(**kwargs)

    if engine == "postgresql":
        import pg8000.dbapi

        kwargs = {
            "host": config["host"],
            "port": int(config["port"]),
            "user": config["username"],
            "password": config.get("password") or "",
            "database": config["database"],
            "timeout": max(timeout_sec, 15),
        }
        if config.get("ssl"):
            kwargs["ssl_context"] = ssl.create_default_context()
        return pg8000.dbapi.connect(**kwargs)

    raise ValueError(f"Unsupported remote engine: {engine}")


class DatabaseAdapter:
    """Dialect-aware connection factory and helper methods for DesktopStore."""

    def __init__(self, data_dir: Path, config: dict[str, Any] | None = None) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.config = normalize_storage_config(config or DEFAULT_STORAGE_CONFIG)
        self.engine = str(self.config["engine"])
        self.table_prefix = str(self.config.get("tablePrefix") or "")
        self.db_path = self.data_dir / "desktop.db"

        # Dialect DDL column types
        if self.engine == "sqlite":
            self.pk_str = "TEXT"
            self.short_str = "TEXT"
            self.long_text = "TEXT"
            self.float_type = "REAL"
            self.bigint_type = "INTEGER"
        elif self.engine == "mysql":
            self.pk_str = "VARCHAR(191)"
            self.short_str = "VARCHAR(255)"
            self.long_text = "LONGTEXT"
            self.float_type = "DOUBLE"
            self.bigint_type = "BIGINT"
        else:  # postgresql
            self.pk_str = "VARCHAR(191)"
            self.short_str = "VARCHAR(255)"
            self.long_text = "TEXT"
            self.float_type = "DOUBLE PRECISION"
            self.bigint_type = "BIGINT"

    def t(self, table_name: str) -> str:
        if not _SAFE_IDENT_RE.match(table_name):
            raise ValueError(f"Invalid table identifier: {table_name}")
        return f"{self.table_prefix}{table_name}"

    def connect(self) -> DBConnection:
        if self.engine == "sqlite":
            conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            return DBConnection(conn, engine="sqlite")
        raw = _open_remote_connection(self.config, timeout_sec=10)
        return DBConnection(raw, engine=self.engine)

    def ensure_sqlite_wal(self, conn: DBConnection) -> None:
        if self.engine == "sqlite":
            conn.execute("PRAGMA journal_mode=WAL;")

    def prepare_ddl_session(self, conn: DBConnection, *, lock_wait_timeout_sec: int = 15) -> None:
        if self.engine == "mysql":
            conn.execute(f"SET SESSION lock_wait_timeout = {max(1, int(lock_wait_timeout_sec))}")

    def table_columns(self, conn: DBConnection, table_name: str) -> set[str]:
        tbl = self.t(table_name)
        if self.engine == "sqlite":
            rows = conn.execute(f"PRAGMA table_info({tbl})").fetchall()
            return {str(row["name"]) for row in rows}
        if self.engine == "mysql":
            rows = conn.execute(
                """
                SELECT COLUMN_NAME AS col_name
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?
                """,
                (tbl,),
            ).fetchall()
            return {str(row["col_name"]) for row in rows}
        rows = conn.execute(
            """
            SELECT column_name AS col_name
            FROM information_schema.columns
            WHERE table_schema = current_schema() AND lower(table_name) = lower(?)
            """,
            (tbl,),
        ).fetchall()
        return {str(row["col_name"]) for row in rows}

    def add_column_safe(
        self,
        conn: DBConnection,
        table_name: str,
        column_name: str,
        column_ddl: str,
        *,
        existing_columns: set[str] | None = None,
        backfill_value: Any = None,
    ) -> bool:
        """Idempotently add a column across SQLite, MySQL, and PostgreSQL with optional NULL backfill."""
        cols = existing_columns if existing_columns is not None else self.table_columns(conn, table_name)
        if column_name in cols:
            return False
        tbl = self.t(table_name)
        col_ident = self._ident(column_name)
        conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col_ident} {column_ddl}")
        if backfill_value is not None:
            conn.execute(
                f"UPDATE {tbl} SET {col_ident} = ? WHERE {col_ident} IS NULL",
                (backfill_value,),
            )
        cols.add(column_name)
        return True

    def create_index_safe(self, conn: DBConnection, index_name: str, table_name: str, columns_sql: str) -> None:
        tbl = self.t(table_name)
        idx = f"{self.table_prefix}{index_name}"
        if self.engine == "mysql":
            existing = conn.execute(
                """
                SELECT 1 FROM INFORMATION_SCHEMA.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND INDEX_NAME = ?
                LIMIT 1
                """,
                (tbl, idx),
            ).fetchone()
            if existing:
                return
            conn.execute(f"CREATE INDEX {idx} ON {tbl}({columns_sql})")
            return
        conn.execute(f"CREATE INDEX IF NOT EXISTS {idx} ON {tbl}({columns_sql})")

    def create_unique_index_safe(
        self,
        conn: DBConnection,
        index_name: str,
        table_name: str,
        columns_sql: str,
        *,
        where_sql: str | None = None,
    ) -> None:
        tbl = self.t(table_name)
        idx = f"{self.table_prefix}{index_name}"
        if self.engine == "mysql":
            existing = conn.execute(
                """
                SELECT 1 FROM INFORMATION_SCHEMA.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND INDEX_NAME = ?
                LIMIT 1
                """,
                (tbl, idx),
            ).fetchone()
            if existing:
                return
            conn.execute(f"CREATE UNIQUE INDEX {idx} ON {tbl}({columns_sql})")
            return
        where_clause = f" WHERE {where_sql}" if where_sql else ""
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {idx} ON {tbl}({columns_sql}){where_clause}")

    def _ident(self, name: str) -> str:
        if name.lower() == "key":
            return "`key`" if self.engine == "mysql" else '"key"'
        return name

    def upsert(
        self,
        conn: DBConnection,
        table_name: str,
        pk_cols: tuple[str, ...],
        data: dict[str, Any],
        update_cols: tuple[str, ...] | None = None,
    ) -> None:
        tbl = self.t(table_name)
        cols = list(data.keys())
        vals = [data[c] for c in cols]
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(self._ident(c) for c in cols)
        upd = [c for c in (update_cols or tuple(cols)) if c not in pk_cols]
        if self.engine == "mysql":
            if upd:
                assigns = ", ".join(f"{self._ident(c)} = VALUES({self._ident(c)})" for c in upd)
                sql = f"INSERT INTO {tbl} ({col_list}) VALUES ({placeholders}) ON DUPLICATE KEY UPDATE {assigns}"
            else:
                sql = f"INSERT IGNORE INTO {tbl} ({col_list}) VALUES ({placeholders})"
        else:
            conflict_cols = ", ".join(self._ident(c) for c in pk_cols)
            if upd:
                assigns = ", ".join(f"{self._ident(c)} = excluded.{self._ident(c)}" for c in upd)
                sql = f"INSERT INTO {tbl} ({col_list}) VALUES ({placeholders}) ON CONFLICT({conflict_cols}) DO UPDATE SET {assigns}"
            else:
                sql = f"INSERT INTO {tbl} ({col_list}) VALUES ({placeholders}) ON CONFLICT({conflict_cols}) DO NOTHING"
        conn.execute(sql, vals)

    @staticmethod
    def escape_like(query: str) -> str:
        escaped = query.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
        return f"%{escaped}%"

    @staticmethod
    def like_expr(column: str) -> str:
        return f"LOWER({column}) LIKE ? ESCAPE '!'"

    @classmethod
    def test_connection(cls, config: dict[str, Any], data_dir: Path) -> dict[str, Any]:
        existing = load_storage_config(data_dir)
        normalized = normalize_storage_config(
            config,
            fallback_password=existing.get("password", "")
            if config.get("engine") == existing.get("engine")
            and config.get("host", existing.get("host")) == existing.get("host")
            and config.get("username", existing.get("username")) == existing.get("username")
            else "",
        )
        t0 = time.perf_counter()
        if normalized["engine"] == "sqlite":
            adapter = cls(data_dir, normalized)
            with adapter.connect() as conn:
                row = conn.execute("SELECT sqlite_version() AS v").fetchone()
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "engine": "sqlite",
                "version": f"SQLite {row['v']}" if row else "SQLite",
                "latencyMs": latency_ms,
                "summary": describe_storage_engine(normalized),
            }

        try:
            raw = _open_remote_connection(normalized, timeout_sec=6)
            conn = DBConnection(raw, engine=normalized["engine"])
            try:
                ver_sql = "SELECT VERSION() AS v" if normalized["engine"] == "mysql" else "SHOW server_version"
                row = conn.execute(ver_sql).fetchone()
                version_text = str(row[0]) if row else normalized["engine"]
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
        except Exception as exc:
            raise ValueError(f"连接 {normalized['engine']} 数据库失败：{exc}") from exc

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "engine": normalized["engine"],
            "version": version_text,
            "latencyMs": latency_ms,
            "summary": describe_storage_engine(normalized),
        }
