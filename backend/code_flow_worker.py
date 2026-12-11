"""Isolated subprocess worker for Product Hub Code Flows.

Communicates with the host process strictly over an authenticated ephemeral
loopback JSON-RPC endpoint (`PH_RPC_URL` + `PH_RPC_TOKEN`), exposing the rich
platform `ctx.*` SDK to user entry code while keeping credentials, DB writes,
and timeouts cleanly isolated from the uvicorn event loop.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import datetime, timezone
import inspect
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
from typing import Any, Callable
import uuid

import httpx


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, set):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def _extract_field_path(item: Any, field_path: str) -> Any:
    if not field_path:
        return None
    if isinstance(item, dict):
        if field_path in item:
            return item[field_path]
        cur: Any = item
        for part in field_path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, (list, tuple)) and part.isdigit():
                idx = int(part)
                cur = cur[idx] if 0 <= idx < len(cur) else None
            else:
                return None
        return cur
    return None


class _WorkerRedactor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self._sorted: list[str] = []

    def register(self, value: Any) -> None:
        if not isinstance(value, str):
            return
        added = False
        with self._lock:
            for cand in (value, value.strip()):
                if len(cand) >= 6 and cand != "***" and cand not in self._secrets:
                    self._secrets.add(cand)
                    added = True
            if added:
                self._sorted = sorted(self._secrets, key=len, reverse=True)

    def register_mapping(self, mapping: dict[str, Any] | None) -> None:
        if not isinstance(mapping, dict):
            return
        for val in mapping.values():
            if isinstance(val, str):
                self.register(val)
            elif isinstance(val, dict):
                self.register_mapping(val)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            items = list(self._sorted)
        if not items:
            return text
        out = text
        for secret in items:
            if secret in out:
                out = out.replace(secret, "***")
        return out

    def redact_obj(self, obj: Any) -> Any:
        if obj is None or isinstance(obj, (int, float, bool)):
            return obj
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            return [self.redact_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return [self.redact_obj(v) for v in obj]
        if isinstance(obj, dict):
            return {str(k): self.redact_obj(v) for k, v in obj.items()}
        return self.redact_text(str(obj))


class _RedactingTextStream(io.TextIOBase):
    def __init__(self, underlying: Any, redactor: _WorkerRedactor) -> None:
        self._underlying = underlying
        self._redactor = redactor

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            s = str(s)
        redacted = self._redactor.redact_text(s)
        res = self._underlying.write(redacted)
        self._underlying.flush()
        return res

    def flush(self) -> None:
        self._underlying.flush()

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return getattr(self._underlying, "encoding", "utf-8")


class _RpcError(RuntimeError):
    pass


class _HostRpcClient:
    _DEFAULT_TIMEOUT_SEC = 60.0
    _METHOD_TIMEOUTS: dict[str, float] = {
        "llm.complete": 120.0,
        "ocr.recognize": 120.0,
        "db.query": 120.0,
        "db.upsert_batch": 120.0,
        "data.emit": 120.0,
        "browser.goto": 90.0,
        "browser.reload": 90.0,
        "browser.switch_proxy": 90.0,
        "browser.rotate_identity": 90.0,
        "browser.cdp_endpoint": 90.0,
        "browser.wait_for_human": 360.0,
        "proxy.resolve": 30.0,
        "proxy.report_failure": 10.0,
    }

    def __init__(self, rpc_url: str, rpc_token: str) -> None:
        self._url = rpc_url
        self._headers = {
            "Authorization": f"Bearer {rpc_token}",
            "Content-Type": "application/json",
        }
        self._client = httpx.Client(timeout=self._DEFAULT_TIMEOUT_SEC, trust_env=False)
        self._lock = threading.Lock()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        payload = {"method": method, "params": params or {}}
        req_timeout = (
            float(timeout)
            if timeout is not None
            else self._METHOD_TIMEOUTS.get(method, self._DEFAULT_TIMEOUT_SEC)
        )
        with self._lock:
            resp = self._client.post(
                self._url,
                headers=self._headers,
                json=payload,
                timeout=req_timeout,
            )
        if resp.status_code != 200:
            raise _RpcError(f"Host RPC HTTP {resp.status_code}: {resp.text[:500]}")
        body = resp.json()
        if not body.get("ok"):
            err_msg = str(body.get("error") or "Host RPC error")
            err_type = str(body.get("errorType") or "RuntimeError")
            if err_type == "PermissionError":
                raise PermissionError(err_msg)
            if err_type == "KeyError":
                raise KeyError(err_msg)
            if err_type == "ValueError":
                raise ValueError(err_msg)
            if err_type == "TimeoutError":
                raise TimeoutError(err_msg)
            raise RuntimeError(err_msg)
        return body.get("result")

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


class _SecretsClient:
    def __init__(self, rpc: _HostRpcClient, redactor: _WorkerRedactor) -> None:
        self._rpc = rpc
        self._redactor = redactor

    def get(self, profile_name: str) -> dict[str, str]:
        data = self._rpc.call("secrets.get", {"profileName": str(profile_name)})
        if isinstance(data, dict):
            self._redactor.register_mapping(data)
            return {str(k): str(v) for k, v in data.items()}
        return {}


class _KvClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        res = self._rpc.call("kv.get", {"namespace": str(namespace), "key": str(key)})
        if isinstance(res, dict) and res.get("found"):
            return res.get("value")
        return default

    def set(self, namespace: str, key: str, value: Any, ttl_seconds: int | None = None) -> bool:
        res = self._rpc.call(
            "kv.set",
            {
                "namespace": str(namespace),
                "key": str(key),
                "value": _json_safe(value),
                "ttlSeconds": ttl_seconds,
            },
        )
        return bool(res.get("written")) if isinstance(res, dict) else bool(res)

    def delete(self, namespace: str, key: str) -> int:
        res = self._rpc.call("kv.delete", {"namespace": str(namespace), "key": str(key)})
        return int(res.get("deleted") or 0) if isinstance(res, dict) else 0


class _CheckpointClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def get(self, name: str, default: Any = None, *, namespace: str | None = None) -> Any:
        res = self._rpc.call(
            "checkpoint.get",
            {"name": str(name), "namespace": namespace},
        )
        if isinstance(res, dict) and res.get("found"):
            return res.get("value")
        return default

    def set(self, name: str, value: Any, *, namespace: str | None = None) -> bool:
        res = self._rpc.call(
            "checkpoint.set",
            {"name": str(name), "value": _json_safe(value), "namespace": namespace},
        )
        return bool(res.get("written")) if isinstance(res, dict) else bool(res)


class _DatasetsClient:
    """Read-only access to persisted Data Center datasets."""

    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def list(self, dataset: str, *, limit: int = 500, offset: int = 0) -> dict[str, Any]:
        res = self._rpc.call(
            "data.list",
            {
                "dataset": str(dataset),
                "limit": max(1, min(1000, int(limit or 500))),
                "offset": max(0, int(offset or 0)),
            },
        )
        return res if isinstance(res, dict) else {"dataset": str(dataset), "items": [], "total": 0, "hasMore": False}

    def read_all(self, dataset: str, *, page_size: int = 500, max_rows: int = 50000) -> list[Any]:
        step = max(1, min(1000, int(page_size or 500)))
        cap = max(1, int(max_rows or 50000))
        out: list[Any] = []
        offset = 0
        while len(out) < cap:
            page = self.list(dataset, limit=min(step, cap - len(out)), offset=offset)
            items = page.get("items")
            if not isinstance(items, list) or not items:
                break
            out.extend(items)
            offset += len(items)
            if not page.get("hasMore"):
                break
        return out


class _DedupeClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def check_new(self, namespace: str, keys: list[Any]) -> list[str]:
        str_keys = [str(k) for k in (keys or []) if k is not None and str(k).strip()]
        if not str_keys:
            return []
        res = self._rpc.call("dedupe.check_new", {"namespace": str(namespace), "keys": str_keys})
        if isinstance(res, dict) and isinstance(res.get("freshKeys"), list):
            return [str(k) for k in res["freshKeys"]]
        return []

    def commit(self, namespace: str, keys: list[Any], ttl_seconds: int = 0) -> int:
        str_keys = [str(k) for k in (keys or []) if k is not None and str(k).strip()]
        if not str_keys:
            return 0
        res = self._rpc.call(
            "dedupe.commit",
            {"namespace": str(namespace), "keys": str_keys, "ttlSeconds": int(ttl_seconds or 0)},
        )
        return int(res.get("committed") or 0) if isinstance(res, dict) else 0


class _DbClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def query(self, sql: str, params: Any = None, profile: str | None = None) -> dict[str, Any]:
        return self._rpc.call(
            "db.query",
            {"sql": str(sql), "params": _json_safe(params), "profile": profile or ""},
        )

    def upsert_batch(
        self,
        table: str,
        rows: list[dict[str, Any]],
        conflict_keys: list[str] | str,
        profile: str | None = None,
    ) -> dict[str, Any]:
        ck = [c.strip() for c in conflict_keys.split(",") if c.strip()] if isinstance(conflict_keys, str) else list(conflict_keys or [])
        return self._rpc.call(
            "db.upsert_batch",
            {
                "table": str(table),
                "rows": _json_safe(rows),
                "conflictKeys": ck,
                "profile": profile or "",
            },
        )


class _LlmClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        json_mode: bool = False,
        temperature: float | None = None,
        model: str | None = None,
        profile: str | None = None,
        max_tokens: int = 2048,
    ) -> dict[str, Any]:
        return self._rpc.call(
            "llm.complete",
            {
                "prompt": str(prompt),
                "system": system,
                "jsonMode": bool(json_mode),
                "temperature": temperature,
                "model": model,
                "profile": profile or "",
                "maxTokens": int(max_tokens or 2048),
            },
        )


class _OcrClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def recognize(
        self,
        image_bytes_or_b64: bytes | str,
        *,
        language: str | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(image_bytes_or_b64, (bytes, bytearray)):
            b64_data = base64.b64encode(bytes(image_bytes_or_b64)).decode("ascii")
        else:
            b64_data = str(image_bytes_or_b64 or "")
        return self._rpc.call(
            "ocr.recognize",
            {
                "imageBase64": b64_data,
                "language": language,
                "profile": profile or "",
            },
        )


class _FileClient:
    def __init__(self, rpc: _HostRpcClient) -> None:
        self._rpc = rpc

    def read_text(self, rel_path: str, profile: str | None = None, encoding: str = "utf-8") -> str:
        res = self._rpc.call(
            "file.read_text",
            {"relPath": str(rel_path), "profile": profile or "", "encoding": encoding},
        )
        return str(res.get("content") or "") if isinstance(res, dict) else str(res or "")

    def write_text(
        self,
        rel_path: str,
        content: str,
        profile: str | None = None,
        encoding: str = "utf-8",
    ) -> dict[str, Any]:
        return self._rpc.call(
            "file.write_text",
            {
                "relPath": str(rel_path),
                "content": str(content),
                "profile": profile or "",
                "encoding": encoding,
            },
        )


class _BrowserClient:
    """Managed browser RPC SDK exposed as `ctx.browser` inside Code Flows."""

    def __init__(self, rpc: _HostRpcClient, redactor: _WorkerRedactor) -> None:
        self._rpc = rpc
        self._redactor = redactor

    def _register_cdp_url(self, ws_url: str) -> None:
        if not ws_url:
            return
        self._redactor.register(ws_url)
        marker = "/devtools/browser/"
        if marker in ws_url:
            token = ws_url.split(marker, 1)[1].split("?", 1)[0].strip()
            if token:
                self._redactor.register(token)

    # 1. Navigation & Page Info
    def goto(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        req_timeout = max(60.0, (float(timeout_ms) / 1000.0) + 30.0)
        res = self._rpc.call(
            "browser.goto",
            {"url": str(url), "waitUntil": str(wait_until), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return res if isinstance(res, dict) else {"url": str(url), "title": "", "status": None}

    def reload(
        self,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        req_timeout = max(60.0, (float(timeout_ms) / 1000.0) + 30.0)
        res = self._rpc.call(
            "browser.reload",
            {"waitUntil": str(wait_until), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return res if isinstance(res, dict) else {"url": "", "title": "", "status": None}

    def back(self, *, timeout_ms: int = 15000) -> dict[str, Any]:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        res = self._rpc.call("browser.back", {"timeoutMs": int(timeout_ms)}, timeout=req_timeout)
        return res if isinstance(res, dict) else {"url": "", "title": ""}

    def url(self) -> str:
        res = self._rpc.call("browser.url", {})
        return str(res.get("url") or "") if isinstance(res, dict) else str(res or "")

    def title(self) -> str:
        res = self._rpc.call("browser.title", {})
        return str(res.get("title") or "") if isinstance(res, dict) else str(res or "")

    def new_tab(
        self,
        url: str | None = None,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        req_timeout = max(60.0, (float(timeout_ms) / 1000.0) + 30.0)
        res = self._rpc.call(
            "browser.new_tab",
            {"url": url, "waitUntil": str(wait_until), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return res if isinstance(res, dict) else {"index": 0, "url": str(url or "")}

    def switch_tab(self, index: int) -> dict[str, Any]:
        res = self._rpc.call("browser.switch_tab", {"index": int(index)})
        return res if isinstance(res, dict) else {"index": int(index), "url": ""}

    def close_tab(self) -> dict[str, Any]:
        res = self._rpc.call("browser.close_tab", {})
        return res if isinstance(res, dict) else {"closed": True, "remaining": 0}

    # 2. Waiting
    def wait_for(
        self,
        selector: str,
        *,
        state: str = "visible",
        timeout_ms: int = 15000,
    ) -> bool:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        res = self._rpc.call(
            "browser.wait_for",
            {"selector": str(selector), "state": str(state), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return bool(res.get("ok")) if isinstance(res, dict) else bool(res)

    def wait_for_url(self, pattern: str, *, timeout_ms: int = 15000) -> str:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        res = self._rpc.call(
            "browser.wait_for_url",
            {"pattern": str(pattern), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return str(res.get("url") or "") if isinstance(res, dict) else str(res or "")

    def sleep(self, ms: int | float) -> None:
        ms_val = max(0, int(ms))
        req_timeout = max(30.0, (ms_val / 1000.0) + 20.0)
        self._rpc.call("browser.sleep", {"ms": ms_val}, timeout=req_timeout)

    # 3. Interaction
    def click(self, selector: str, *, timeout_ms: int = 10000, force: bool = False) -> None:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        self._rpc.call(
            "browser.click",
            {"selector": str(selector), "timeoutMs": int(timeout_ms), "force": bool(force)},
            timeout=req_timeout,
        )

    def fill(self, selector: str, value: Any, *, timeout_ms: int = 10000) -> None:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        self._rpc.call(
            "browser.fill",
            {"selector": str(selector), "value": str(value), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )

    def type(self, selector: str, text: str, *, delay_ms: int = 30, timeout_ms: int = 10000) -> None:
        est_sec = (len(str(text)) * max(0, int(delay_ms)) + int(timeout_ms)) / 1000.0
        req_timeout = max(45.0, est_sec + 25.0)
        self._rpc.call(
            "browser.type",
            {
                "selector": str(selector),
                "text": str(text),
                "delayMs": int(delay_ms),
                "timeoutMs": int(timeout_ms),
            },
            timeout=req_timeout,
        )

    def press(self, key: str, selector: str | None = None, *, timeout_ms: int = 10000) -> None:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        self._rpc.call(
            "browser.press",
            {"key": str(key), "selector": selector, "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )

    def select(self, selector: str, value: Any, *, timeout_ms: int = 10000) -> None:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        self._rpc.call(
            "browser.select",
            {"selector": str(selector), "value": _json_safe(value), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )

    def hover(self, selector: str, *, timeout_ms: int = 10000) -> None:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 20.0)
        self._rpc.call(
            "browser.hover",
            {"selector": str(selector), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )

    def scroll(
        self,
        delta_y: int | float = 800,
        selector: str | None = None,
        *,
        to_bottom: bool = False,
    ) -> None:
        self._rpc.call(
            "browser.scroll",
            {"deltaY": float(delta_y), "selector": selector, "toBottom": bool(to_bottom)},
        )

    # 4. Extraction & JS
    def text(self, selector: str, *, timeout_ms: int = 5000) -> str:
        req_timeout = max(30.0, (float(timeout_ms) / 1000.0) + 15.0)
        res = self._rpc.call(
            "browser.text",
            {"selector": str(selector), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return str(res.get("text") or "") if isinstance(res, dict) else str(res or "")

    def html(self, selector: str | None = None, *, timeout_ms: int = 5000) -> str:
        req_timeout = max(30.0, (float(timeout_ms) / 1000.0) + 15.0)
        res = self._rpc.call(
            "browser.html",
            {"selector": selector, "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        return str(res.get("html") or "") if isinstance(res, dict) else str(res or "")

    def attr(self, selector: str, name: str, *, timeout_ms: int = 5000) -> str | None:
        req_timeout = max(30.0, (float(timeout_ms) / 1000.0) + 15.0)
        res = self._rpc.call(
            "browser.attr",
            {"selector": str(selector), "name": str(name), "timeoutMs": int(timeout_ms)},
            timeout=req_timeout,
        )
        if isinstance(res, dict):
            val = res.get("value")
            return None if val is None else str(val)
        return None if res is None else str(res)

    def query_all(
        self,
        selector: str,
        fields: dict[str, str] | None = None,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        res = self._rpc.call(
            "browser.query_all",
            {
                "selector": str(selector),
                "fields": dict(fields) if isinstance(fields, dict) else None,
                "limit": max(1, int(limit or 200)),
            },
        )
        if isinstance(res, dict) and isinstance(res.get("items"), list):
            return res["items"]
        return list(res) if isinstance(res, list) else []

    def eval(self, expression: str, arg: Any = None) -> Any:
        payload: dict[str, Any] = {"expression": str(expression)}
        if arg is not None:
            payload["arg"] = _json_safe(arg)
            payload["hasArg"] = True
        res = self._rpc.call("browser.eval", payload)
        return res.get("value") if isinstance(res, dict) else res

    # 5. Network Capture & Session State
    def start_capture(
        self,
        url_pattern: str,
        *,
        methods: list[str] | None = None,
        json_only: bool = True,
    ) -> str:
        res = self._rpc.call(
            "browser.start_capture",
            {
                "urlPattern": str(url_pattern),
                "methods": list(methods) if methods is not None else None,
                "jsonOnly": bool(json_only),
            },
        )
        return str(res.get("captureId") or "") if isinstance(res, dict) else str(res or "")

    def read_captured(
        self,
        capture_id: str,
        *,
        clear: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        res = self._rpc.call(
            "browser.read_captured",
            {"captureId": str(capture_id), "clear": bool(clear), "limit": max(1, int(limit or 100))},
        )
        if isinstance(res, dict) and isinstance(res.get("items"), list):
            return res["items"]
        return list(res) if isinstance(res, list) else []

    def stop_capture(self, capture_id: str) -> None:
        self._rpc.call("browser.stop_capture", {"captureId": str(capture_id)})

    def wait_response(
        self,
        url_pattern: str,
        *,
        timeout_ms: int = 15000,
        json_only: bool = True,
    ) -> dict[str, Any]:
        req_timeout = max(45.0, (float(timeout_ms) / 1000.0) + 25.0)
        res = self._rpc.call(
            "browser.wait_response",
            {"urlPattern": str(url_pattern), "timeoutMs": int(timeout_ms), "jsonOnly": bool(json_only)},
            timeout=req_timeout,
        )
        return res if isinstance(res, dict) else {}

    def cookies(self, urls: list[str] | None = None) -> list[dict[str, Any]]:
        res = self._rpc.call(
            "browser.cookies",
            {"urls": list(urls) if urls is not None else None},
        )
        if isinstance(res, dict):
            for sec in res.get("secretsToRedact") or ():
                self._redactor.register(sec)
            items = res.get("cookies")
            return list(items) if isinstance(items, list) else []
        return list(res) if isinstance(res, list) else []

    def set_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self._rpc.call("browser.set_cookies", {"cookies": _json_safe(list(cookies or []))})

    # 6. Screenshot & Human-in-the-Loop
    def screenshot(
        self,
        *,
        full_page: bool = False,
        selector: str | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        res = self._rpc.call(
            "browser.screenshot",
            {"fullPage": bool(full_page), "selector": selector, "label": str(label or "")},
        )
        return res if isinstance(res, dict) else {"path": "", "bytes": 0}

    def wait_for_human(
        self,
        title: str,
        instructions: str = "",
        *,
        input_fields: list[dict[str, Any]] | None = None,
        timeout_seconds: int = 300,
    ) -> dict[str, Any]:
        t_sec = max(5, int(timeout_seconds or 300))
        req_timeout = max(60.0, float(t_sec) + 30.0)
        res = self._rpc.call(
            "browser.wait_for_human",
            {
                "title": str(title),
                "instructions": str(instructions or ""),
                "inputFields": _json_safe(list(input_fields or [])),
                "timeoutSeconds": t_sec,
            },
            timeout=req_timeout,
        )
        return res if isinstance(res, dict) else {}

    # 7. Runtime & Anti-Bot Controls
    def block_resources(self, types: list[str] | tuple[str, ...] = ("image", "media", "font")) -> None:
        self._rpc.call("browser.block_resources", {"types": [str(t) for t in (types or ())]})

    def switch_proxy(self, profile: str | None = None) -> dict[str, Any]:
        res = self._rpc.call("browser.switch_proxy", {"profile": profile})
        return res if isinstance(res, dict) else {}

    def rotate_identity(self, *, proxy_profile: str | None = None) -> dict[str, Any]:
        res = self._rpc.call("browser.rotate_identity", {"proxyProfile": proxy_profile})
        return res if isinstance(res, dict) else {}

    # 8. Controlled CDP Escape Hatch (Approach C)
    def cdp_endpoint(self) -> str:
        res = self._rpc.call("browser.cdp_endpoint", {})
        ws_url = str(res.get("wsUrl") or "") if isinstance(res, dict) else str(res or "")
        self._register_cdp_url(ws_url)
        return ws_url

    @staticmethod
    def _pick_cdp_page(context: Any, page_index: int | None, current_url: str) -> Any:
        pages = [p for p in getattr(context, "pages", ()) if not p.is_closed()]
        if not pages:
            return None
        if isinstance(page_index, int) and 0 <= page_index < len(pages):
            if not current_url or pages[page_index].url == current_url:
                return pages[page_index]
        if current_url:
            for p in pages:
                if p.url == current_url:
                    return p
        return pages[-1]

    @contextmanager
    def playwright(self):
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        if in_loop:
            raise RuntimeError(
                "检测到当前处于 async 事件循环中，sync `ctx.browser.playwright()` 无法运行；"
                "请改用 `async with ctx.browser.async_playwright() as (browser, context, page):`。"
            )
        meta = self._rpc.call("browser.cdp_endpoint", {})
        ws_url = str(meta.get("wsUrl") or "") if isinstance(meta, dict) else str(meta or "")
        if not ws_url:
            raise RuntimeError("托管浏览器未返回本地 CDP 地址。")
        self._register_cdp_url(ws_url)
        page_index = meta.get("pageIndex") if isinstance(meta, dict) else None
        current_url = str(meta.get("currentUrl") or "") if isinstance(meta, dict) else ""

        from playwright.sync_api import sync_playwright as _sync_playwright

        pw = _sync_playwright().start()
        try:
            browser = pw.chromium.connect_over_cdp(ws_url, timeout=15000)
            if not browser.contexts:
                raise RuntimeError("通过 CDP 连接托管浏览器失败：没有可用的默认上下文。")
            context = browser.contexts[0]
            page = self._pick_cdp_page(context, page_index, current_url) or context.new_page()
            yield browser, context, page
        finally:
            # Disconnect client only — NEVER call browser.close() which would kill host's browser.
            with suppress(Exception):
                pw.stop()

    @asynccontextmanager
    async def async_playwright(self):
        meta = await asyncio.to_thread(self._rpc.call, "browser.cdp_endpoint", {})
        ws_url = str(meta.get("wsUrl") or "") if isinstance(meta, dict) else str(meta or "")
        if not ws_url:
            raise RuntimeError("托管浏览器未返回本地 CDP 地址。")
        self._register_cdp_url(ws_url)
        page_index = meta.get("pageIndex") if isinstance(meta, dict) else None
        current_url = str(meta.get("currentUrl") or "") if isinstance(meta, dict) else ""

        from playwright.async_api import async_playwright as _async_playwright

        pw = await _async_playwright().start()
        try:
            browser = await pw.chromium.connect_over_cdp(ws_url, timeout=15000)
            if not browser.contexts:
                raise RuntimeError("通过 CDP 连接托管浏览器失败：没有可用的默认上下文。")
            context = browser.contexts[0]
            page = self._pick_cdp_page(context, page_index, current_url)
            if page is None:
                page = await context.new_page()
            yield browser, context, page
        finally:
            with suppress(Exception):
                await pw.stop()


class _HttpHelper:
    """Sync HTTP client helper wrapping `httpx.Client` with retries, counters, and dynamic proxy resolution."""

    def __init__(
        self,
        rpc: _HostRpcClient,
        redactor: _WorkerRedactor,
        *,
        run_id: str = "",
        default_timeout: float = 30.0,
        default_retries: int = 0,
        default_backoff: float = 0.5,
    ) -> None:
        self._rpc = rpc
        self._redactor = redactor
        self._session_key_prefix = f"http:{run_id or 'worker'}"
        self.default_timeout = default_timeout
        self.default_retries = default_retries
        self.default_backoff = default_backoff
        self._stats = {"requests": 0, "errors": 0, "retries": 0}
        self._default_client = httpx.Client(timeout=default_timeout, follow_redirects=True)
        self._proxy_cache: dict[str, str | None] = {}
        self._proxy_meta_cache: dict[str, dict[str, Any]] = {}

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def _register_proxy_url_secret(self, proxy_url: str | None) -> None:
        if not isinstance(proxy_url, str) or "@" not in proxy_url:
            return
        creds = proxy_url.split("://", 1)[-1].split("@", 1)[0]
        if ":" in creds:
            raw_pw = creds.split(":", 1)[1]
            self._redactor.register(raw_pw)
            with suppress(Exception):
                from urllib.parse import unquote
                decoded_pw = unquote(raw_pw)
                if decoded_pw and decoded_pw != raw_pw:
                    self._redactor.register(decoded_pw)

    def _resolve_proxy_meta(
        self,
        proxy_profile: str | None = None,
        *,
        force_rotate: bool = False,
    ) -> dict[str, Any]:
        key = str(proxy_profile or "__task__")
        if not force_rotate and key in self._proxy_meta_cache:
            cached = self._proxy_meta_cache[key]
            # Dynamic pools always ask the host so per_request rotates and sticky leases respect TTL/eviction.
            if cached.get("sourceType") != "dynamic_pool":
                return cached

        res = self._rpc.call(
            "proxy.resolve",
            {
                "profile": proxy_profile or "",
                "forceRotate": bool(force_rotate),
                "sessionKey": f"{self._session_key_prefix}:{key}",
            },
        )
        raw_url = res.get("proxyUrl") if isinstance(res, dict) else None
        proxy_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
        source_type = res.get("sourceType") if isinstance(res, dict) else None
        rotation_policy = res.get("rotationPolicy") if isinstance(res, dict) else None
        profile_id = res.get("profileId") if isinstance(res, dict) else None

        self._register_proxy_url_secret(proxy_url)

        meta = {
            "proxyUrl": proxy_url,
            "sourceType": source_type,
            "rotationPolicy": rotation_policy,
            "profileId": profile_id,
        }
        self._proxy_meta_cache[key] = meta
        if source_type != "dynamic_pool":
            self._proxy_cache[key] = proxy_url
        else:
            self._proxy_cache.pop(key, None)
        return meta

    def resolve_proxy_url(
        self,
        proxy_profile: str | None = None,
        *,
        force_rotate: bool = False,
    ) -> str | None:
        meta = self._resolve_proxy_meta(proxy_profile, force_rotate=force_rotate)
        return meta.get("proxyUrl")

    def rotate_proxy(self, proxy_profile: str | None = None) -> str | None:
        """Force-evict the current leased IP (if dynamic) and acquire a fresh proxy URL."""
        key = str(proxy_profile or "__task__")
        self._proxy_cache.pop(key, None)
        self._proxy_meta_cache.pop(key, None)
        meta = self._resolve_proxy_meta(proxy_profile, force_rotate=True)
        return meta.get("proxyUrl")

    def _report_proxy_failure(
        self,
        *,
        proxy_profile: str | None,
        meta: dict[str, Any],
        proxy_url: str | None,
        reason: str,
    ) -> None:
        if not proxy_url or meta.get("sourceType") != "dynamic_pool":
            return
        with suppress(Exception):
            self._rpc.call(
                "proxy.report_failure",
                {
                    "profile": proxy_profile or "",
                    "profileId": meta.get("profileId"),
                    "proxyUrl": proxy_url,
                    "reason": self._redactor.redact_text(str(reason or ""))[:300],
                },
            )

    @contextmanager
    def client(
        self,
        *,
        timeout: float | None = None,
        follow_redirects: bool = True,
        proxy_profile: str | None = None,
        proxy: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        resolved_proxy = proxy or (self.resolve_proxy_url(proxy_profile) if proxy_profile is not None else self.resolve_proxy_url(None))
        kwargs: dict[str, Any] = {
            "timeout": timeout if timeout is not None else self.default_timeout,
            "follow_redirects": follow_redirects,
        }
        if resolved_proxy:
            kwargs["proxy"] = resolved_proxy
        if headers:
            kwargs["headers"] = headers
        with httpx.Client(**kwargs) as cli:
            yield cli

    def request(
        self,
        method: str,
        url: str,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        backoff_factor: float | None = None,
        proxy_profile: str | None = None,
        proxy: str | None = None,
        follow_redirects: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        max_retries = self.default_retries if retries is None else max(0, int(retries))
        backoff = self.default_backoff if backoff_factor is None else float(backoff_factor)
        req_timeout = self.default_timeout if timeout is None else float(timeout)

        active_meta: dict[str, Any] = {}
        resolved_proxy: str | None = None
        force_next_rotate = False

        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            if proxy:
                resolved_proxy = proxy
                active_meta = {}
            elif (
                attempt == 0
                or force_next_rotate
                or active_meta.get("rotationPolicy") == "per_request"
            ):
                active_meta = self._resolve_proxy_meta(
                    proxy_profile if proxy_profile is not None else None,
                    force_rotate=force_next_rotate,
                )
                resolved_proxy = active_meta.get("proxyUrl")
                force_next_rotate = False

            self._stats["requests"] += 1
            try:
                if resolved_proxy or not follow_redirects:
                    cli_kwargs: dict[str, Any] = {
                        "timeout": req_timeout,
                        "follow_redirects": follow_redirects,
                    }
                    if resolved_proxy:
                        cli_kwargs["proxy"] = resolved_proxy
                    with httpx.Client(**cli_kwargs) as cli:
                        resp = cli.request(method, url, **kwargs)
                else:
                    resp = self._default_client.request(method, url, timeout=req_timeout, **kwargs)

                if resp.status_code == 407 and resolved_proxy and active_meta.get("sourceType") == "dynamic_pool":
                    self._report_proxy_failure(
                        proxy_profile=proxy_profile,
                        meta=active_meta,
                        proxy_url=resolved_proxy,
                        reason="HTTP 407 Proxy Authentication Required",
                    )
                    if attempt < max_retries:
                        force_next_rotate = True
                        self._stats["retries"] += 1
                        time.sleep(backoff * (2 ** attempt))
                        continue

                if attempt < max_retries and (resp.status_code == 429 or resp.status_code >= 500):
                    self._stats["retries"] += 1
                    time.sleep(backoff * (2 ** attempt))
                    continue
                return resp
            except (httpx.ProxyError, httpx.ConnectError, httpx.TimeoutException) as exc:
                last_exc = exc
                self._stats["errors"] += 1
                if resolved_proxy and active_meta.get("sourceType") == "dynamic_pool":
                    self._report_proxy_failure(
                        proxy_profile=proxy_profile,
                        meta=active_meta,
                        proxy_url=resolved_proxy,
                        reason=f"{type(exc).__name__}: {exc}",
                    )
                    force_next_rotate = True
                if attempt < max_retries:
                    self._stats["retries"] += 1
                    time.sleep(backoff * (2 ** attempt))
                    continue
                raise
            except httpx.NetworkError as exc:
                last_exc = exc
                self._stats["errors"] += 1
                if attempt < max_retries:
                    self._stats["retries"] += 1
                    time.sleep(backoff * (2 ** attempt))
                    continue
                raise
            except Exception:
                self._stats["errors"] += 1
                raise
        assert last_exc is not None
        raise last_exc

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PUT", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("PATCH", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("HEAD", url, **kwargs)

    def close(self) -> None:
        try:
            self._default_client.close()
        except Exception:
            pass


class StageHandle:
    def __init__(self, ctx: CodeFlowContext, stage_id: str, name: str, label: str) -> None:
        self._ctx = ctx
        self.id = stage_id
        self.name = name
        self.label = label
        self.metrics: dict[str, Any] = {}

    def metric(self, key: str, value: Any) -> None:
        self.metrics[str(key)] = _json_safe(value)

    def log(self, message: str, level: str = "info", **fields: Any) -> None:
        self._ctx.log(message, level=level, **fields)


class _StageContextManager:
    def __init__(self, ctx: CodeFlowContext, name: str, label: str | None = None) -> None:
        self._ctx = ctx
        self._name = str(name or "").strip() or f"stage_{uuid.uuid4().hex[:6]}"
        self._label = str(label or self._name).strip()
        self._handle: StageHandle | None = None

    def __enter__(self) -> StageHandle:
        stage_id = self._ctx._allocate_stage_id(self._name)
        handle = StageHandle(self._ctx, stage_id, self._name, self._label)
        self._handle = handle
        self._ctx._stage_stack.append(handle)
        self._ctx._rpc.call(
            "stage.start",
            {
                "id": stage_id,
                "name": self._name,
                "label": self._label,
                "startedAt": _utc_now_iso(),
            },
        )
        return handle

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        handle = self._handle
        if self._ctx._stage_stack and self._ctx._stage_stack[-1] is handle:
            self._ctx._stage_stack.pop()
        if handle is not None:
            if exc_type is None:
                self._ctx._rpc.call(
                    "stage.finish",
                    {
                        "id": handle.id,
                        "status": "completed",
                        "metrics": self._ctx._redactor.redact_obj(_json_safe(handle.metrics)),
                        "finishedAt": _utc_now_iso(),
                    },
                )
            else:
                err_msg = self._ctx._redactor.redact_text(f"{exc_type.__name__}: {exc_val}")
                self._ctx._rpc.call(
                    "stage.finish",
                    {
                        "id": handle.id,
                        "status": "failed",
                        "error": err_msg,
                        "metrics": self._ctx._redactor.redact_obj(_json_safe(handle.metrics)),
                        "finishedAt": _utc_now_iso(),
                    },
                )
        return False


class CodeFlowContext:
    """Platform SDK object passed into `def run(ctx):` inside the worker subprocess."""

    def __init__(
        self,
        *,
        rpc: _HostRpcClient,
        redactor: _WorkerRedactor,
        inputs: dict[str, Any],
        dry_run: bool,
        run_id: str,
        flow_id: str,
        mode: str,
    ) -> None:
        self._rpc = rpc
        self._redactor = redactor
        self.inputs = dict(inputs or {})
        self.dry_run = bool(dry_run)
        self.run_id = str(run_id)
        self.flow_id = str(flow_id)
        self.mode = str(mode)

        self.secrets = _SecretsClient(rpc, redactor)
        self.browser = _BrowserClient(rpc, redactor)
        self.http = _HttpHelper(rpc, redactor, run_id=self.run_id)
        self.kv = _KvClient(rpc)
        self.checkpoint = _CheckpointClient(rpc)
        self.datasets = _DatasetsClient(rpc)
        self.dedupe = _DedupeClient(rpc)
        self.db = _DbClient(rpc)
        self.llm = _LlmClient(rpc)
        self.ocr = _OcrClient(rpc)
        self.file = _FileClient(rpc)

        self._stage_stack: list[StageHandle] = []
        self._stage_counts: dict[str, int] = {}

    def _allocate_stage_id(self, name: str) -> str:
        count = self._stage_counts.get(name, 0) + 1
        self._stage_counts[name] = count
        return name if count == 1 else f"{name}_{count}"

    @property
    def active_stage_id(self) -> str | None:
        return self._stage_stack[-1].id if self._stage_stack else None

    def stage(self, name: str, label: str | None = None) -> _StageContextManager:
        return _StageContextManager(self, name, label)

    def log(self, message: str, level: str = "info", **fields: Any) -> None:
        redacted_msg = self._redactor.redact_text(str(message))
        redacted_fields = self._redactor.redact_obj(_json_safe(fields)) if fields else {}
        self._rpc.call(
            "log.append",
            {
                "stageId": self.active_stage_id,
                "level": str(level or "info").lower(),
                "message": redacted_msg,
                "fields": redacted_fields,
                "timestamp": _utc_now_iso(),
            },
        )

    def emit(
        self,
        dataset: str,
        items: Any,
        *,
        business_key: str | Callable[[Any], Any] | None = None,
        mode: str = "full",
        dedupe_namespace: str | None = None,
        dedupe_key: str | Callable[[Any], Any] | None = None,
    ) -> dict[str, Any]:
        ds_name = str(dataset or "").strip()
        if not ds_name:
            raise ValueError("dataset 名称不能为空。")
        norm_mode = str(mode or "full").strip().lower()
        if norm_mode not in ("full", "incremental"):
            raise ValueError("ctx.emit mode 必须为 'full' 或 'incremental'。")

        if items is None:
            items_list: list[Any] = []
        elif isinstance(items, list):
            items_list = items
        elif isinstance(items, tuple):
            items_list = list(items)
        else:
            items_list = [items]

        def _extract_keys(spec: str | Callable[[Any], Any] | None) -> tuple[str | None, list[str | None] | None]:
            key_field: str | None = None
            key_vals: list[str | None] | None = None
            if callable(spec):
                key_vals = []
                for item in items_list:
                    raw_val = spec(item)
                    if raw_val is None or isinstance(raw_val, (bool, dict, list)):
                        key_vals.append(None)
                    else:
                        s = str(raw_val).strip()
                        key_vals.append(s or None)
            elif isinstance(spec, str) and spec.strip():
                key_field = spec.strip()
                key_vals = []
                for item in items_list:
                    raw_val = _extract_field_path(item, key_field)
                    if raw_val is None or isinstance(raw_val, (bool, dict, list)):
                        key_vals.append(None)
                    else:
                        s = str(raw_val).strip()
                        key_vals.append(s or None)
            return key_field, key_vals

        business_key_field, business_keys = _extract_keys(business_key)
        dedupe_key_field, dedupe_keys = _extract_keys(dedupe_key) if dedupe_key is not None else (None, None)

        payload: dict[str, Any] = {
            "dataset": ds_name,
            "items": _json_safe(items_list),
            "businessKeyField": business_key_field,
            "businessKeys": business_keys,
            "mode": norm_mode,
            "dedupeNamespace": dedupe_namespace,
            "stageId": self.active_stage_id,
        }
        if dedupe_key is not None:
            payload["dedupeKeyField"] = dedupe_key_field
            payload["dedupeKeys"] = dedupe_keys

        return self._rpc.call("data.emit", payload)


def _run_worker_main() -> int:
    rpc_url = os.environ.pop("PH_RPC_URL", "").strip()
    rpc_token = os.environ.pop("PH_RPC_TOKEN", "").strip()
    if not rpc_url or not rpc_token:
        sys.stderr.write("Missing PH_RPC_URL or PH_RPC_TOKEN\n")
        return 2

    redactor = _WorkerRedactor()
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr
    sys.stdout = _RedactingTextStream(orig_stdout, redactor)
    sys.stderr = _RedactingTextStream(orig_stderr, redactor)

    rpc = _HostRpcClient(rpc_url, rpc_token)
    ctx: CodeFlowContext | None = None
    try:
        boot = rpc.call("run.bootstrap", {})
        for sec in boot.get("secretValuesToRedact") or ():
            redactor.register(sec)
        entry_code = str(boot.get("entryCode") or "")
        inputs = boot.get("inputs") if isinstance(boot.get("inputs"), dict) else {}
        run_id = str(boot.get("runId") or "")
        flow_id = str(boot.get("flowId") or "")
        dry_run = bool(boot.get("dryRun"))
        mode = str(boot.get("mode") or ("dry_run" if dry_run else "production"))

        code_modules_dir = str(boot.get("codeModulesDir") or "").strip()
        if code_modules_dir and code_modules_dir not in sys.path:
            sys.path.insert(0, code_modules_dir)

        ctx = CodeFlowContext(
            rpc=rpc,
            redactor=redactor,
            inputs=inputs,
            dry_run=dry_run,
            run_id=run_id,
            flow_id=flow_id,
            mode=mode,
        )

        script_globals: dict[str, Any] = {
            "__name__": f"code_flow_{flow_id}",
            "__builtins__": __builtins__,
        }
        compiled = compile(entry_code, f"<code_flow:{flow_id}>", "exec")
        exec(compiled, script_globals)  # noqa: S102
        run_fn = script_globals.get("run")
        if not callable(run_fn):
            raise ValueError("Code Flow 必须定义可调用的 `def run(ctx):` 函数。")

        res = run_fn(ctx)
        if inspect.isawaitable(res):
            res = asyncio.run(res)

        rpc.call(
            "run.complete",
            {
                "result": redactor.redact_obj(_json_safe(res)),
                "httpStats": ctx.http.stats,
            },
        )
        return 0
    except BaseException as exc:
        err_text = redactor.redact_text(f"{type(exc).__name__}: {exc}")
        tb_text = redactor.redact_text(traceback.format_exc())
        try:
            rpc.call(
                "run.fail",
                {
                    "error": err_text,
                    "traceback": tb_text,
                    "httpStats": ctx.http.stats if ctx is not None else {},
                },
            )
        except Exception:
            sys.stderr.write(f"{err_text}\n{tb_text}\n")
        return 1
    finally:
        if ctx is not None:
            ctx.http.close()
        rpc.close()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(_run_worker_main())
