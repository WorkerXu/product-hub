"""Isolated child-process executor for `code.script` (`purePython`) nodes.

Never runs synchronous user Python `exec()` on the host asyncio event loop.
Enforces clean process-group termination (`SIGTERM` -> grace -> `SIGKILL`) on
timeout or task cancellation.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
import io
import json
import os
from pathlib import Path
import re
import signal
import sys
import traceback
from typing import Any


_SENSITIVE_ARG_RE = re.compile(
    r"(secret|token|password|passwd|pwd|apikey|api_key|signkey|sign_key|decryptkey|decrypt_key|privatekey|private_key|authorization|cookie|registrationid)",
    re.IGNORECASE,
)


def _json_safe(value: Any, _depth: int = 0) -> Any:
    if _depth > 16:
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, _depth + 1) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in value.items()}
    return str(value)


def _collect_sensitive_values(mapping: dict[str, Any]) -> list[str]:
    vals: set[str] = set()
    for k, v in (mapping or {}).items():
        if _SENSITIVE_ARG_RE.search(str(k)) and isinstance(v, str) and len(v.strip()) >= 3:
            vals.add(v)
            vals.add(v.strip())
    return sorted(vals, key=len, reverse=True)


def _redact_text(text: str, secrets_list: list[str]) -> str:
    out = text
    for sec in secrets_list:
        if sec and sec in out:
            out = out.replace(sec, "***")
    return out


async def _terminate_process_group(proc: asyncio.subprocess.Process | None, *, grace_sec: float = 0.8) -> None:
    if proc is None or proc.returncode is not None:
        return
    pid = proc.pid
    try:
        if sys.platform != "win32" and pid:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    except Exception:
        with suppress(Exception):
            proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        return
    except asyncio.TimeoutError:
        pass
    try:
        if sys.platform != "win32" and pid:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except Exception:
        with suppress(Exception):
            proc.kill()
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=3.0)


async def exec_pure_python_subprocess(
    *,
    code: str,
    args: dict[str, Any],
    vars_dict: dict[str, Any],
    state_raw: dict[str, Any],
    dry_run: bool,
    code_modules_dir: Path | None = None,
) -> tuple[Any, dict[str, Any], list[str]]:
    """Run a `purePython` `code.script` node inside an isolated child Python process."""
    payload = {
        "code": code,
        "args": _json_safe(args),
        "vars": _json_safe(vars_dict),
        "state": _json_safe(state_raw),
        "dry_run": bool(dry_run),
        "code_modules_dir": str(code_modules_dir) if code_modules_dir else "",
    }
    secret_vals = _collect_sensitive_values(args)
    stdin_bytes = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    env: dict[str, str] = {}
    for k in (
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TZ",
        "VIRTUAL_ENV",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
    ):
        if k in os.environ:
            env[k] = os.environ[k]
    py_parts: list[str] = []
    if code_modules_dir and code_modules_dir.is_dir():
        py_parts.append(str(code_modules_dir))
    if os.environ.get("PYTHONPATH"):
        py_parts.append(os.environ["PYTHONPATH"])
    if py_parts:
        env["PYTHONPATH"] = os.pathsep.join(py_parts)
    env["PYTHONUNBUFFERED"] = "1"

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(Path(__file__).resolve()),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=(sys.platform != "win32"),
        )
        stdout_bytes, stderr_bytes = await proc.communicate(stdin_bytes)
    except (asyncio.CancelledError, TimeoutError):
        await _terminate_process_group(proc)
        raise
    finally:
        if proc is not None and proc.returncode is None:
            await _terminate_process_group(proc)

    raw_out = stdout_bytes.decode("utf-8", errors="replace").strip()
    raw_err = stderr_bytes.decode("utf-8", errors="replace").strip()
    if not raw_out:
        err_msg = _redact_text(raw_err or f"Python 脚本子进程异常退出 (exit={proc.returncode})", secret_vals)
        raise RuntimeError(err_msg)

    try:
        envelope = json.loads(raw_out)
    except ValueError as exc:
        err_msg = _redact_text(raw_err or raw_out[:500], secret_vals)
        raise RuntimeError(f"Python 脚本子进程输出解析失败：{err_msg}") from exc

    logs = [_redact_text(str(line), secret_vals) for line in (envelope.get("logs") or [])]
    if raw_err:
        logs.extend(_redact_text(line, secret_vals) for line in raw_err.splitlines() if line.strip())

    if not envelope.get("ok"):
        err_text = _redact_text(str(envelope.get("error") or "Python 脚本执行失败"), secret_vals)
        err_type = str(envelope.get("errorType") or "RuntimeError")
        if err_type == "ValueError":
            raise ValueError(err_text)
        raise RuntimeError(err_text)

    state_after = envelope.get("state") if isinstance(envelope.get("state"), dict) else {}
    return envelope.get("result"), state_after, logs


class _SubprocessStateProxy:
    def __init__(self, initial: dict[str, Any]) -> None:
        self.raw = dict(initial or {})

    def get(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)

    def set(self, key: str, value: Any) -> Any:
        self.raw[key] = value
        return value

    async def set_value(self, key: str, value: Any) -> Any:
        self.raw[key] = value
        return value

    async def append_value(self, key: str, value: Any) -> int:
        cur = self.raw.setdefault(key, [])
        if isinstance(cur, list):
            if isinstance(value, list):
                cur.extend(value)
            else:
                cur.append(value)
            return len(cur)
        self.raw[key] = [cur, value]
        return len(self.raw[key])


class _SubprocessScriptContext:
    def __init__(self, *, args: dict[str, Any], vars_dict: dict[str, Any], state: _SubprocessStateProxy, dry_run: bool) -> None:
        import httpx  # noqa: PLC0415

        self.page = None
        self.context = None
        self.args = args
        self.vars = vars_dict
        self.state = state
        self.session = None
        self.artifacts = None
        self.http = httpx
        self.dry_run = dry_run


def _worker_entrypoint() -> int:
    real_stdout = sys.stdout
    captured_out = io.StringIO()
    captured_err = io.StringIO()
    try:
        raw_in = sys.stdin.read()
        payload = json.loads(raw_in) if raw_in.strip() else {}
        code = str(payload.get("code") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        vars_dict = payload.get("vars") if isinstance(payload.get("vars"), dict) else {}
        state_proxy = _SubprocessStateProxy(payload.get("state") if isinstance(payload.get("state"), dict) else {})
        dry_run = bool(payload.get("dry_run"))
        code_modules_dir = str(payload.get("code_modules_dir") or "").strip()
        if code_modules_dir and code_modules_dir not in sys.path:
            sys.path.insert(0, code_modules_dir)

        ctx = _SubprocessScriptContext(
            args=args,
            vars_dict=vars_dict,
            state=state_proxy,
            dry_run=dry_run,
        )
        script_globals: dict[str, Any] = {"__builtins__": __builtins__}

        sys.stdout = captured_out
        sys.stderr = captured_err
        try:
            exec(compile(code, "<code.script>", "exec"), script_globals)  # noqa: S102
            run_fn = script_globals.get("run")
            if not callable(run_fn):
                raise ValueError("Python 脚本节点必须定义 `async def run(ctx):` 或 `def run(ctx):`。")
            res = run_fn(ctx)
            if inspect.isawaitable(res):
                res = asyncio.run(res)
        finally:
            sys.stdout = real_stdout
            sys.stderr = sys.__stderr__

        logs = [line for line in captured_out.getvalue().splitlines() if line]
        logs.extend(line for line in captured_err.getvalue().splitlines() if line)
        out_payload = {
            "ok": True,
            "result": _json_safe(res),
            "state": _json_safe(state_proxy.raw),
            "logs": logs[:500],
        }
        real_stdout.write(json.dumps(out_payload, ensure_ascii=False, default=str))
        real_stdout.flush()
        return 0
    except BaseException as exc:
        sys.stdout = real_stdout
        sys.stderr = sys.__stderr__
        logs = [line for line in captured_out.getvalue().splitlines() if line]
        logs.extend(line for line in captured_err.getvalue().splitlines() if line)
        out_payload = {
            "ok": False,
            "errorType": type(exc).__name__,
            "error": str(exc),
            "traceback": traceback.format_exc(),
            "logs": logs[:500],
        }
        real_stdout.write(json.dumps(out_payload, ensure_ascii=False, default=str))
        real_stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(_worker_entrypoint())
