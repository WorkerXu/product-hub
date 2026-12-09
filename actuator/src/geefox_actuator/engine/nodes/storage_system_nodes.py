"""Executors for Storage & Controlled System nodes (`io.file`, `io.database`, `system.shell`)."""

from __future__ import annotations

import asyncio
import csv
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
from typing import Any

import openpyxl

from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.nodes.data_nodes import _load_artifact_or_file, _unwrap_items_if_envelope
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_WRITE_FILE_OPS = {"writeText", "appendText", "writeJson", "writeCsv", "fromArtifact"}
_DB_WRITE_OPS = {"upsertBatch", "insert", "upsert", "update", "delete"}
_SQL_WRITE_START_RE = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(INSERT|UPDATE|DELETE|REPLACE|MERGE|UPSERT|CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|ATTACH|DETACH|VACUUM|REINDEX|CALL|EXEC|EXECUTE)\b",
    re.IGNORECASE | re.DOTALL,
)
_SQL_READ_ONLY_START_RE = re.compile(
    r"^\s*(?:--[^\n]*\n\s*|/\*.*?\*/\s*)*(SELECT|WITH|EXPLAIN|SHOW|DESCRIBE|DESC)\b",
    re.IGNORECASE | re.DOTALL,
)
_SQL_DANGEROUS_KEYWORD_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|REPLACE|MERGE|CREATE|ALTER|DROP|TRUNCATE|ATTACH|DETACH|VACUUM)\b",
    re.IGNORECASE,
)


def _is_sql_write_operation(op: str, sql: str) -> bool:
    clean_op = str(op or "").strip()
    if clean_op in _DB_WRITE_OPS or clean_op.lower() in {"upsertbatch", "insert", "upsert", "update", "delete"}:
        return True
    stripped = str(sql or "").strip()
    if not stripped:
        return clean_op.lower() != "query"
    if _SQL_WRITE_START_RE.match(stripped):
        return True
    if ";" in stripped.rstrip(";"):
        return True
    if _SQL_DANGEROUS_KEYWORD_RE.search(stripped):
        return True
    if clean_op.lower() == "query":
        return False
    return not bool(_SQL_READ_ONLY_START_RE.match(stripped))


def _get_dryrun_file_sandbox(scope: ExecutionScope) -> Path:
    existing = getattr(scope.state_store, "_dryrun_file_sandbox", None)
    if isinstance(existing, Path) and existing.exists():
        return existing
    run_id = str(scope.to_eval_dict().get("$runId") or "dryrun").strip() or "dryrun"
    sandbox = Path(tempfile.mkdtemp(prefix=f"product_hub_dryrun_{run_id}_"))
    setattr(scope.state_store, "_dryrun_file_sandbox", sandbox)
    tracked = getattr(scope.state_store, "_dryrun_sandbox_dirs", None)
    if tracked is None:
        tracked = set()
        setattr(scope.state_store, "_dryrun_sandbox_dirs", tracked)
    tracked.add(sandbox)
    return sandbox


def _confine_path(root_dir: Path, raw_path: str, *, allow_empty: bool = False) -> Path:
    clean = str(raw_path or "").strip()
    if not clean:
        if allow_empty:
            return root_dir
        raise ValueError("必须指定授权根目录下的文件路径。")
    candidate = Path(clean)
    resolved = candidate.resolve() if candidate.is_absolute() else (root_dir / candidate).resolve()
    try:
        resolved.relative_to(root_dir)
    except ValueError as exc:
        raise ValueError(f"路径越界：严格禁止访问授权目录「{root_dir}」之外的文件（{resolved}）。") from exc
    return resolved


async def exec_io_file(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取本地文件授权配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("io.file", profile_id)
    pvals = prof["values"]

    root_dir = Path(str(pvals.get("rootDir") or "").strip()).expanduser().resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    op = str(resolve_value(cfg.get("operation", "readJson"), scope) or "readJson")
    if op in _WRITE_FILE_OPS and not bool(pvals.get("allowWrite")):
        raise ValueError(f"授权配置「{prof['name']}」未勾选写入权限，禁止执行 {op}。")

    rel_path = str(resolve_value(cfg.get("path", ""), scope) or "")
    target = _confine_path(root_dir, rel_path, allow_empty=(op == "listDir"))
    encoding = str(resolve_value(cfg.get("encoding", "utf-8"), scope) or "utf-8")
    is_dry_run = scope.is_dry_run
    write_target = target
    intended_path = str(target)
    if is_dry_run and op in _WRITE_FILE_OPS:
        sandbox_root = _get_dryrun_file_sandbox(scope)
        rel_inside = target.relative_to(root_dir)
        write_target = (sandbox_root / rel_inside).resolve()
        if op == "appendText" and not write_target.exists() and target.is_file():
            write_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, write_target)

    out: dict[str, Any] = {
        "path": str(write_target),
        "content": "",
        "items": [],
        "count": 0,
        "files": [],
        "artifact": None,
        "sizeBytes": 0,
    }
    if is_dry_run and op in _WRITE_FILE_OPS:
        out["dryRunSimulated"] = True
        out["blockedSideEffect"] = "file_write"
        out["intendedPath"] = intended_path
        out["sandboxPath"] = str(write_target)

    if op == "listDir":
        if not target.exists() or not target.is_dir():
            raise ValueError(f"目录不存在：{target}")
        pattern = str(resolve_value(cfg.get("globPattern", "*"), scope) or "*")
        entries = []
        for p in sorted(target.glob(pattern)):
            rel = str(p.relative_to(root_dir)).replace("\\", "/")
            entries.append({"name": p.name, "path": rel, "isDir": p.is_dir(), "sizeBytes": p.stat().st_size if p.is_file() else 0})
        out["files"] = entries
        out["count"] = len(entries)
        return out

    if op == "readText":
        txt = await asyncio.to_thread(target.read_text, encoding=encoding)
        out["content"] = txt
        out["sizeBytes"] = target.stat().st_size
        return out

    if op == "readJson":
        raw_txt = await asyncio.to_thread(target.read_text, encoding=encoding)
        parsed = json.loads(raw_txt)
        out["content"] = raw_txt
        if isinstance(parsed, list):
            out["items"] = parsed
            out["count"] = len(parsed)
        elif isinstance(parsed, dict):
            out["items"] = [parsed]
            out["count"] = 1
        out["sizeBytes"] = target.stat().st_size
        return out

    if op == "readCsv":
        raw_txt = await asyncio.to_thread(target.read_text, encoding=encoding)
        rows = [dict(r) for r in csv.DictReader(StringIO(raw_txt))]
        out["content"] = raw_txt
        out["items"] = rows
        out["count"] = len(rows)
        out["sizeBytes"] = target.stat().st_size
        return out

    if op == "readExcel":
        def _read_xlsx() -> list[dict[str, Any]]:
            wb = openpyxl.load_workbook(target, data_only=True, read_only=True)
            try:
                ws = wb.active
                if ws is None:
                    return []
                rows_raw = list(ws.iter_rows(values_only=True))
                if not rows_raw:
                    return []
                headers = [str(h if h is not None else f"col_{i}") for i, h in enumerate(rows_raw[0])]
                return [{headers[i]: (row[i] if i < len(row) else None) for i in range(len(headers))} for row in rows_raw[1:]]
            finally:
                wb.close()

        items = await asyncio.to_thread(_read_xlsx)
        out["items"] = items
        out["count"] = len(items)
        out["sizeBytes"] = target.stat().st_size
        return out

    if op in ("writeText", "appendText"):
        txt = str(resolve_value(cfg.get("content", ""), scope) or "")
        write_target.parent.mkdir(parents=True, exist_ok=True)
        if op == "appendText":
            def _append() -> None:
                with write_target.open("a", encoding=encoding) as f:
                    f.write(txt)
            await asyncio.to_thread(_append)
        else:
            await asyncio.to_thread(write_target.write_text, txt, encoding=encoding)
        out["content"] = txt
        out["sizeBytes"] = write_target.stat().st_size
        return out

    if op == "writeJson":
        data = _unwrap_items_if_envelope(resolve_value(cfg.get("data"), scope))
        if isinstance(data, str) and data.strip().startswith(("{", "[")):
            try:
                data = json.loads(data)
            except ValueError:
                pass
        dumped = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        write_target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(write_target.write_text, dumped, encoding=encoding)
        out["content"] = dumped
        out["count"] = len(data) if isinstance(data, list) else (1 if data is not None else 0)
        out["sizeBytes"] = write_target.stat().st_size
        return out

    if op == "writeCsv":
        data = _unwrap_items_if_envelope(resolve_value(cfg.get("data"), scope))
        rows = list(data) if isinstance(data, list) else ([data] if data is not None else [])
        dict_rows = [r if isinstance(r, dict) else {"value": r} for r in rows]
        headers = list(dict.fromkeys(k for r in dict_rows for k in r.keys())) or ["value"]
        buf = StringIO()
        writer = csv.DictWriter(buf, fieldnames=headers)
        writer.writeheader()
        for r in dict_rows:
            writer.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in r.items()})
        csv_text = buf.getvalue()
        write_target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(write_target.write_text, csv_text, encoding="utf-8-sig" if encoding.lower() == "utf-8" else encoding)
        out["count"] = len(dict_rows)
        out["sizeBytes"] = write_target.stat().st_size
        return out

    if op == "toArtifact":
        raw_bytes = await asyncio.to_thread(target.read_bytes)
        art = session.artifacts.save_bytes(raw_bytes, target.name)
        out["artifact"] = art
        out["sizeBytes"] = len(raw_bytes)
        return out

    if op == "fromArtifact":
        aid = str(resolve_value(cfg.get("artifactId", ""), scope) or "").strip()
        _, raw_bytes, _ = _load_artifact_or_file(aid, session.artifacts)
        write_target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(write_target.write_bytes, raw_bytes)
        out["sizeBytes"] = len(raw_bytes)
        return out

    raise ValueError(f"不支持的文件操作：{op}")


def _validate_sql_ident(name: str, label: str) -> str:
    clean = str(name or "").strip()
    if not _SQL_IDENT_RE.fullmatch(clean):
        raise ValueError(f"无效的{label}名称：{clean!r}（仅允许字母、数字和下划线）")
    return clean


def _prepare_sql_and_params(sql: str, raw_params: Any, driver: str) -> tuple[str, Any]:
    if raw_params is None or raw_params == "":
        return sql, ()
    if isinstance(raw_params, str):
        parsed = json.loads(raw_params)
    else:
        parsed = raw_params

    if driver == "sqlite":
        return sql, parsed

    # Convert :named and ? positional placeholders to %s + tuple for pg8000 / pymysql
    if isinstance(parsed, dict):
        ordered: list[Any] = []

        def _repl(match: re.Match[str]) -> str:
            ordered.append(parsed.get(match.group(1)))
            return "%s"

        rewritten = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", _repl, sql)
        return rewritten, tuple(ordered)

    if isinstance(parsed, (list, tuple)):
        return sql.replace("?", "%s"), tuple(parsed)
    return sql, (parsed,)


async def exec_io_database(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取数据库连接配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("io.database", profile_id)
    pvals = prof["values"]
    driver = str(pvals.get("driver") or "sqlite")

    op = str(resolve_value(cfg.get("operation", "query"), scope) or "query")
    sql = str(resolve_value(cfg.get("sql", ""), scope) or "").strip()
    raw_params = resolve_value(cfg.get("params", "[]"), scope)

    def _open_conn():
        if driver == "sqlite":
            raw_path = Path(str(pvals.get("sqlitePath") or "geefox_data.db").strip())
            db_path = raw_path if raw_path.is_absolute() else (node_manager.root.parent / "db" / raw_path)
            db_path.parent.mkdir(parents=True, exist_ok=True)
            return sqlite3.connect(db_path, timeout=15.0)
        if driver == "postgresql":
            import pg8000.dbapi as pg8000  # noqa: PLC0415

            return pg8000.connect(
                host=str(pvals.get("host") or "127.0.0.1"),
                port=int(pvals.get("port") or 5432),
                database=str(pvals.get("database") or ""),
                user=str(pvals.get("username") or ""),
                password=str(pvals.get("password") or ""),
                timeout=15,
            )
        if driver == "mysql":
            import pymysql  # noqa: PLC0415

            return pymysql.connect(
                host=str(pvals.get("host") or "127.0.0.1"),
                port=int(pvals.get("port") or 3306),
                database=str(pvals.get("database") or ""),
                user=str(pvals.get("username") or ""),
                password=str(pvals.get("password") or ""),
                connect_timeout=10,
                read_timeout=30,
            )
        raise ValueError(f"不支持的数据库驱动：{driver}")

    if op == "upsertBatch":
        table = _validate_sql_ident(str(resolve_value(cfg.get("table", ""), scope) or ""), "数据表")
        raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
        items_list = [r for r in (raw_items if isinstance(raw_items, list) else []) if isinstance(r, dict)]
        if not items_list:
            res: dict[str, Any] = {"rows": [], "rowCount": 0, "affected": 0, "columns": []}
            if scope.is_dry_run:
                res["dryRunSimulated"] = True
                res["blockedSideEffect"] = "database_write"
            return res
        raw_conflicts = resolve_value(cfg.get("conflictKeys", []), scope) or []
        if isinstance(raw_conflicts, str):
            conflict_cols = [_validate_sql_ident(c, "冲突列") for c in raw_conflicts.split(",") if c.strip()]
        else:
            conflict_cols = [_validate_sql_ident(str(c), "冲突列") for c in raw_conflicts if str(c).strip()]

        cols = [_validate_sql_ident(c, "字段") for c in dict.fromkeys(k for row in items_list for k in row.keys())]
        if scope.is_dry_run:
            return {
                "rows": [],
                "rowCount": 0,
                "affected": 0,
                "columns": cols,
                "dryRunSimulated": True,
                "blockedSideEffect": "database_write",
                "operation": op,
                "driver": driver,
                "preview": {
                    "table": table,
                    "conflictKeys": conflict_cols,
                    "wouldAffect": len(items_list),
                    "sampleItems": items_list[:3],
                },
            }
        q = "`" if driver == "mysql" else '"'
        quoted_cols = ", ".join(f"{q}{c}{q}" for c in cols)
        ph = "?" if driver == "sqlite" else "%s"
        placeholders = ", ".join(ph for _ in cols)
        update_cols = [c for c in cols if c not in conflict_cols] or cols

        if driver in ("sqlite", "postgresql"):
            if conflict_cols:
                conflict_sql = ", ".join(f"{q}{c}{q}" for c in conflict_cols)
                set_sql = ", ".join(f"{q}{c}{q}=excluded.{q}{c}{q}" for c in update_cols)
                stmt = f"INSERT INTO {q}{table}{q} ({quoted_cols}) VALUES ({placeholders}) ON CONFLICT({conflict_sql}) DO UPDATE SET {set_sql}"
            else:
                stmt = f"INSERT INTO {q}{table}{q} ({quoted_cols}) VALUES ({placeholders})"
        else:
            if conflict_cols:
                set_sql = ", ".join(f"{q}{c}{q}=VALUES({q}{c}{q})" for c in update_cols)
                stmt = f"INSERT INTO {q}{table}{q} ({quoted_cols}) VALUES ({placeholders}) ON DUPLICATE KEY UPDATE {set_sql}"
            else:
                stmt = f"INSERT INTO {q}{table}{q} ({quoted_cols}) VALUES ({placeholders})"

        rows_params = [
            tuple(json.dumps(row.get(c), ensure_ascii=False) if isinstance(row.get(c), (dict, list)) else row.get(c) for c in cols)
            for row in items_list
        ]

        def _exec_batch() -> int:
            conn = _open_conn()
            try:
                cur = conn.cursor()
                cur.executemany(stmt, rows_params)
                affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(rows_params)
                conn.commit()
                return affected
            finally:
                conn.close()

        affected = await asyncio.to_thread(_exec_batch)
        return {"rows": [], "rowCount": 0, "affected": affected, "columns": cols}

    if not sql:
        raise ValueError("SQL 语句不能为空。")
    if scope.is_dry_run and _is_sql_write_operation(op, sql):
        return {
            "rows": [],
            "rowCount": 0,
            "affected": 0,
            "columns": [],
            "dryRunSimulated": True,
            "blockedSideEffect": "database_write",
            "operation": op,
            "driver": driver,
            "preview": {"sql": sql[:500]},
        }
    prepared_sql, prepared_params = _prepare_sql_and_params(sql, raw_params, driver)

    def _exec_single() -> dict[str, Any]:
        conn = _open_conn()
        try:
            cur = conn.cursor()
            cur.execute(prepared_sql, prepared_params)
            if op == "query":
                columns = [desc[0] for desc in (cur.description or [])]
                fetched = cur.fetchall() if cur.description else []
                rows = [dict(zip(columns, r)) for r in fetched]
                return {"rows": rows, "rowCount": len(rows), "affected": 0, "columns": columns}
            affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            conn.commit()
            return {"rows": [], "rowCount": 0, "affected": affected, "columns": []}
        finally:
            conn.close()

    return await asyncio.to_thread(_exec_single)


async def exec_system_shell(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法校验命令白名单。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("system.shell", profile_id)
    pvals = prof["values"]

    if pvals.get("confirmRisk") is not True:
        raise ValueError("「受控本地命令执行」未在节点管理器确认安全风险授权，已拒绝执行。")

    raw_cmd = str(resolve_value(cfg.get("command", ""), scope) or "").strip()
    if not raw_cmd or any(sep in raw_cmd for sep in ("/", "\\", ";", "&", "|", " ")):
        raise ValueError("命令名仅允许填写单个白名单可执行文件名，禁止包含路径分隔符或复合操作符。")

    allowed = {c.strip().lower() for c in str(pvals.get("allowedCommands") or "").split(",") if c.strip()}
    allowed_stems = {Path(c).stem.lower() for c in allowed}
    if raw_cmd.lower() not in allowed and Path(raw_cmd).stem.lower() not in allowed_stems:
        raise ValueError(f"命令「{raw_cmd}」不在授权白名单 ({', '.join(sorted(allowed))}) 中。")

    exe_path = shutil.which(raw_cmd)
    if not exe_path:
        raise ValueError(f"在系统 PATH 中找不到命令「{raw_cmd}」。")

    raw_args = resolve_value(cfg.get("args", []), scope) or []
    arg_list = [str(a) for a in raw_args] if isinstance(raw_args, list) else [x.strip() for x in str(raw_args).split(",") if x.strip()]

    raw_cwd = str(resolve_value(cfg.get("cwd", ""), scope) or "").strip() or str(pvals.get("defaultCwd") or "").strip()
    cwd_path: str | None = None
    if raw_cwd:
        resolved_cwd = Path(raw_cwd).expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise ValueError(f"工作目录不存在：{resolved_cwd}")
        cwd_path = str(resolved_cwd)

    max_timeout = max(1, int(pvals.get("maxTimeoutSeconds") or 30))
    req_timeout = max(1, int(resolve_value(cfg.get("timeoutSeconds", 30), scope) or 30))
    timeout_s = min(max_timeout, req_timeout)

    if scope.is_dry_run:
        return {
            "exitCode": 0,
            "stdout": "",
            "stderr": "",
            "durationMs": 0.0,
            "ok": True,
            "dryRunSimulated": True,
            "blockedSideEffect": "system_shell",
            "command": raw_cmd,
            "args": arg_list,
            "cwd": cwd_path or "",
        }

    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        exe_path,
        *arg_list,
        cwd=cwd_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        raise ValueError(f"命令「{raw_cmd}」执行超过 {timeout_s} 秒上限，已强制终止。") from None

    duration_ms = round((time.perf_counter() - t0) * 1000, 1)
    exit_code = int(proc.returncode or 0)
    return {
        "exitCode": exit_code,
        "stdout": stdout_b.decode("utf-8", errors="replace"),
        "stderr": stderr_b.decode("utf-8", errors="replace"),
        "durationMs": duration_ms,
        "ok": exit_code == 0,
    }
