"""Interactive BrowserSession, NetworkTap ring buffer, and local ArtifactStore."""

from __future__ import annotations

import asyncio
import base64
import csv
import fnmatch
import hashlib
import io
import json
import mimetypes
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit
from playwright.async_api import BrowserContext, Error as PlaywrightError, Page, Response

from geefox_actuator.browser.dom_distiller import (
    detect_page_diagnostics,
    distill_live_dom,
    inspect_dom_subtree,
    pick_element_at_point,
)
from geefox_actuator.browser.humanize import (
    resolve_effective_platform,
    resolve_session_humanize_preset,
)
from geefox_actuator.browser.locator import resolve_smart_locator, test_and_highlight_locator
from geefox_actuator.browser.provider import BrowserProvider, create_browser_provider
from geefox_actuator.browser.proxy import (
    LocalProxyBridge,
    ProxySpec,
    needs_local_socks_bridge,
    proxy_spec_to_playwright_dict,
)
from geefox_actuator.engine.debug import sample_value
from geefox_actuator.models.events import LocatorTestResult, utc_now_iso


_UNSET = object()
_SENSITIVE_REQ_KEYS = {
    "password", "passwd", "pwd", "token", "access_token", "refresh_token",
    "secret", "secretkey", "secret_key", "authorization", "cookie", "cookies",
    "apikey", "api_key", "sessionid",
}
_SAFE_REQ_HEADERS = {"content-type", "accept", "x-requested-with", "referer"}
_SENSITIVE_HTTP_HEADERS = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "proxy-authorization",
    "www-authenticate",
    "proxy-authenticate",
    "x-auth-token",
    "x-csrf-token",
})


def sanitize_http_headers(raw_headers: dict[str, Any] | None) -> dict[str, str]:
    """Strip sensitive auth/cookie/key HTTP headers case-insensitively."""
    if not isinstance(raw_headers, dict):
        return {}
    clean: dict[str, str] = {}
    for raw_k, raw_v in raw_headers.items():
        k = str(raw_k or "").strip()
        if not k:
            continue
        low = k.lower()
        if low in _SENSITIVE_HTTP_HEADERS or any(
            tok in low for tok in ("authorization", "cookie", "secret", "password", "api-key", "apikey", "auth-token")
        ):
            continue
        clean[low] = str(raw_v or "")[:1000]
    return clean


def _redact_json_obj(val: Any, depth: int = 5) -> Any:
    if depth <= 0:
        return val
    if isinstance(val, dict):
        return {
            k: ("[redacted]" if str(k).lower() in _SENSITIVE_REQ_KEYS else _redact_json_obj(v, depth - 1))
            for k, v in val.items()
        }
    if isinstance(val, list):
        return [_redact_json_obj(item, depth - 1) for item in val[:20]]
    return val


def _redact_post_data(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            redacted = json.dumps(_redact_json_obj(parsed), ensure_ascii=False, default=str)
            return redacted[:500]
        except Exception:
            pass
    # Redact form-encoded secrets like key=val&password=xxx
    text = re.sub(
        r"(?i)((?:^|&)(?:password|passwd|pwd|token|access_token|refresh_token|secret|apikey|api_key)=)[^&]*",
        r"\1[redacted]",
        text,
    )
    return text[:500]


def _infer_json_schema(value: Any, depth: int = 3) -> Any:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        item_schema: Any = "any"
        if value and depth > 0:
            item_schema = _infer_json_schema(value[0], depth - 1)
        return {"type": "array", "length": len(value), "itemSchema": item_schema}
    if isinstance(value, dict):
        if depth <= 0:
            return {"type": "object", "keys": list(value.keys())[:15]}
        return {str(k): _infer_json_schema(v, depth - 1) for k, v in list(value.items())[:20]}
    return type(value).__name__


def _detect_json_list_paths(body: Any, max_depth: int = 4) -> list[dict[str, Any]]:
    dict_lists: list[dict[str, Any]] = []
    scalar_lists: list[dict[str, Any]] = []

    def _walk(val: Any, path: str, depth: int) -> None:
        if depth > max_depth:
            return
        if isinstance(val, list):
            if not val:
                return
            first_dict = next((item for item in val if isinstance(item, dict)), None)
            if first_dict is not None:
                dict_lists.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemKeys": [str(k) for k in list(first_dict.keys())[:15]],
                })
            else:
                scalar_lists.append({
                    "path": path or "$root",
                    "length": len(val),
                    "itemKeys": [],
                })
            return
        if isinstance(val, dict):
            for k, v in list(val.items())[:30]:
                next_path = f"{path}.{k}" if path else str(k)
                _walk(v, next_path, depth + 1)

    _walk(body, "", 0)
    chosen = dict_lists if dict_lists else scalar_lists
    chosen.sort(key=lambda item: item["length"], reverse=True)
    return chosen[:5]


def _merge_pending_fingerprint(
    existing: dict[str, Any] | None,
    override: dict[str, Any] | None,
) -> dict[str, Any]:
    merged = dict(existing or {})
    if not isinstance(override, dict):
        return merged
    if override.get("seedMode") == "random_per_run":
        merged.pop("seed", None)
    for k, v in override.items():
        if v is None or v == "inherit":
            continue
        if isinstance(v, str) and not v.strip() and k in ("gpuRenderer", "webrtcIp"):
            continue
        merged[k] = v
    return merged


def matches_url_pattern(url: str, pattern: str) -> bool:
    if not pattern:
        return True
    if pattern.startswith("re:"):
        return bool(re.search(pattern[3:], url))
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatch(url, pattern) or fnmatch.fnmatch(url, f"*{pattern}*")
    return pattern in url


class ArtifactStore:
    """Pure local filesystem artifact repository (zero S3/cloud lock-in)."""

    def __init__(self, root_dir: str | Path = "artifacts") -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._records: list[dict[str, Any]] = []

    def save_bytes(self, data: bytes, filename: str, mime_type: str | None = None) -> dict[str, Any]:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", filename) or "artifact.bin"
        artifact_id = f"{uuid.uuid4().hex[:10]}_{safe_name}"
        dest = self.root_dir / artifact_id
        dest.write_bytes(data)
        sha256 = hashlib.sha256(data).hexdigest()
        guessed_mime = mime_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        meta = {
            "artifactId": artifact_id,
            "filename": safe_name,
            "path": str(dest),
            "url": f"/artifacts/{artifact_id}",
            "mimeType": guessed_mime,
            "sizeBytes": len(data),
            "sha256": sha256,
            "createdAt": utc_now_iso(),
        }
        self._records.append(meta)
        return meta

    def export_dataset(
        self,
        items: list[Any],
        dataset_name: str,
        fmt: str,
        custom_path: str = "",
    ) -> dict[str, Any]:
        ext = fmt.lower()
        filename = custom_path or f"{dataset_name}.{ext}"
        if ext == "jsonl":
            payload = "\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in items).encode("utf-8")
            mime = "application/x-ndjson"
        elif ext == "csv":
            buf = io.StringIO()
            dict_rows = [r if isinstance(r, dict) else {"value": r} for r in items]
            headers = list(dict.fromkeys(k for r in dict_rows for k in r.keys()))
            writer = csv.DictWriter(buf, fieldnames=headers or ["value"])
            writer.writeheader()
            for r in dict_rows:
                writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in r.items()})
            payload = buf.getvalue().encode("utf-8-sig")
            mime = "text/csv"
        elif ext == "xlsx":
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.title = (dataset_name or "data")[:31]
            dict_rows = [r if isinstance(r, dict) else {"value": r} for r in items]
            headers = list(dict.fromkeys(k for r in dict_rows for k in r.keys())) or ["value"]
            ws.append(headers)
            for r in dict_rows:
                row_vals = []
                for h in headers:
                    v = r.get(h)
                    if isinstance(v, (dict, list)):
                        row_vals.append(json.dumps(v, ensure_ascii=False, default=str))
                    elif v is None or isinstance(v, (str, int, float, bool)):
                        row_vals.append(v)
                    else:
                        row_vals.append(str(v))
                ws.append(row_vals)
            out_buf = io.BytesIO()
            wb.save(out_buf)
            payload = out_buf.getvalue()
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            payload = json.dumps(items, ensure_ascii=False, indent=2, default=str).encode("utf-8")
            mime = "application/json"
        return self.save_bytes(payload, Path(filename).name, mime_type=mime)

    @property
    def records(self) -> list[dict[str, Any]]:
        return list(self._records)


class NetworkTapBuffer:
    """Race-free ring buffer capturing XHR/Fetch responses matching a URL pattern."""

    def __init__(
        self,
        tap_name: str,
        url_pattern: str,
        max_items: int = 100,
        *,
        methods: list[str] | None = None,
        json_only: bool = False,
    ) -> None:
        self.tap_name = tap_name
        self.url_pattern = url_pattern
        self.methods: set[str] | None = (
            {str(m).strip().upper() for m in methods if str(m).strip()} if methods else None
        )
        self.json_only = bool(json_only)
        self.entries: deque[dict[str, Any]] = deque(maxlen=max_items)
        self._new_item_event = asyncio.Event()

    def push(self, item: dict[str, Any]) -> None:
        self.entries.append(item)
        self._new_item_event.set()

    def pop_entries(self, *, clear: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        cap = max(1, int(limit or 100))
        items = list(self.entries)[:cap]
        if clear:
            if len(items) >= len(self.entries):
                self.entries.clear()
            else:
                for _ in range(len(items)):
                    self.entries.popleft()
        return items

    async def wait_entry(self, timeout_ms: int = 15000) -> dict[str, Any] | None:
        if self.entries:
            return self.entries.popleft()
        self._new_item_event.clear()
        if timeout_ms > 0:
            try:
                await asyncio.wait_for(self._new_item_event.wait(), timeout=timeout_ms / 1000.0)
            except TimeoutError:
                return None
        if self.entries:
            return self.entries.popleft()
        return None

    async def read(self, mode: str = "latest", wait_timeout_ms: int = 5000) -> Any:
        if not self.entries and wait_timeout_ms > 0:
            self._new_item_event.clear()
            try:
                await asyncio.wait_for(self._new_item_event.wait(), timeout=wait_timeout_ms / 1000.0)
            except TimeoutError:
                pass

        if not self.entries:
            return [] if mode in ("all", "popAll") else None

        if mode == "latest":
            return self.entries[-1]["body"]
        if mode == "popAll":
            items = [e["body"] for e in self.entries]
            self.entries.clear()
            return items
        return [e["body"] for e in self.entries]


@dataclass
class PreviewPress:
    gesture_id: str
    page: Page
    version: str
    point: tuple[float, float]


class BrowserSession:
    """Stateful Playwright BrowserContext + Page stack + Recon/NetworkTap manager.

    Used both for batch workflow execution and long-lived interactive debugging
    shared between geefox-orchestrator and geefox-agent!
    """

    def __init__(
        self,
        session_id: str | None = None,
        provider: BrowserProvider | None = None,
        headless: bool = True,
        artifact_dir: str | Path = "artifacts",
    ) -> None:
        self.session_id = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        self.generation = uuid.uuid4().hex
        self.headless = headless
        self.provider = provider or create_browser_provider("playwright", headless=headless)
        self.artifacts = ArtifactStore(artifact_dir)
        self.context: BrowserContext | None = None
        self._page_stack: list[Page] = []
        self._active_page: Page | None = None
        self._owned_pages: set[Page] = set()
        self._retained_pages: set[Page] = set()
        self._preview_sources: dict[str, BrowserSession] = {}
        self._parent_preview_session: BrowserSession | None = None
        self.network_taps: dict[str, NetworkTapBuffer] = {}
        self.recent_api_log: deque[dict[str, Any]] = deque(maxlen=60)
        self._last_main_status: int | None = None
        self._recent_console_errors: deque[str] = deque(maxlen=10)
        self._started = False
        self._browser_disabled = False
        self._pending_browser_config: dict[str, Any] | None = None
        self.execution_lock = asyncio.Lock()
        self.preview_lock = asyncio.Lock()
        self.awaiting_human: bool = False
        self.browser_revision = 0
        self._preview_popup: tuple[Page, str, float] | None = None
        self._preview_press: PreviewPress | None = None
        self.active_http_proxy: ProxySpec | None = None
        self.active_browser_proxy: ProxySpec | None = None
        self.explicit_direct_proxy: bool = False
        self._active_proxy_bridge: LocalProxyBridge | None = None
        self._rotate_cursors: dict[str, int] = {}
        self.active_fingerprint: dict[str, Any] | None = None
        self.pending_fingerprint_config: dict[str, Any] | None = None
        self._cloak_profile_dir: Path | None = None
        self._cloak_profile_name: str | None = None
        self._pending_force_geoip_refresh: bool = False
        self.humanize_preset: str | None = None
        self.default_cloak_humanize_preset: str | None = None

    def effective_humanize_preset(
        self, node_override: Any = None, *, fallback_if_off: str | None = None
    ) -> str:
        return resolve_session_humanize_preset(
            self, node_override, fallback_if_off=fallback_if_off
        )

    def effective_platform(self) -> str:
        return resolve_effective_platform(self)

    @property
    def is_started(self) -> bool:
        return self._started and self.context is not None

    def set_browser_disabled(self, disabled: bool) -> None:
        self._browser_disabled = disabled
        if disabled:
            self._pending_browser_config = None

    def configure_browser_launch(
        self,
        *,
        ctx_opts: dict[str, Any],
        headers: dict[str, str] | None = None,
        cookies: list[dict[str, Any]] | None = None,
        blocked_types: set[str] | None = None,
        viewport: dict[str, int] | None = None,
    ) -> None:
        self._browser_disabled = False
        self._pending_browser_config = {
            "ctx_opts": dict(ctx_opts),
            "headers": dict(headers or {}),
            "cookies": list(cookies or []),
            "blocked_types": set(blocked_types or ()),
            "viewport": dict(viewport) if viewport else None,
        }

    def _is_cloak_native_viewport(self) -> bool:
        if getattr(self.provider, "kind", "") != "cloakbrowser":
            return False
        fp = self.active_fingerprint or getattr(self.provider, "active_fingerprint", None)
        if isinstance(fp, dict):
            return fp.get("viewportMode") == "native"
        if isinstance(self.pending_fingerprint_config, dict) and self.pending_fingerprint_config.get("viewportMode") in ("native", "custom"):
            return self.pending_fingerprint_config.get("viewportMode") == "native"
        return False

    async def apply_browser_config(self, page: Page, cfg: dict[str, Any]) -> None:
        if cfg.get("viewport") and not self._is_cloak_native_viewport() and not getattr(self.provider, "preserves_user_viewport", False):
            await page.set_viewport_size(cfg["viewport"])
        page_scoped = bool(getattr(self.provider, "page_scoped_routing_only", False))
        headers = cfg.get("headers") or {}
        if headers:
            header_map = {k: str(v) for k, v in headers.items()}
            if page_scoped:
                await page.set_extra_http_headers(header_map)
            else:
                await page.context.set_extra_http_headers(header_map)
        cookies = cfg.get("cookies") or []
        if cookies:
            await page.context.add_cookies(cookies)
        blocked_set = cfg.get("blocked_types") or set()
        if blocked_set:
            async def _block_handler(route: Any) -> None:
                if route.request.resource_type in blocked_set:
                    await route.abort()
                else:
                    await route.continue_()

            if page_scoped:
                await page.route("**/*", _block_handler)
            else:
                await page.context.route("**/*", _block_handler)

    async def ensure_started(self, **context_opts: Any) -> Page:
        if self._browser_disabled:
            raise RuntimeError("当前流程在「流程入口」中设为纯无浏览器模式 (none)，禁止启动或访问浏览器节点。")
        pending = self._pending_browser_config
        if self._started and self.context:
            # Prune closed pages except if stack becomes empty
            self._page_stack = [p for p in self._page_stack if not p.is_closed()]
            if not self._page_stack:
                page = await self.context.new_page()
                self.push_page(page)
            else:
                page = self.current_page
            if pending is not None:
                self._pending_browser_config = None
                await self.apply_browser_config(page, pending)
            return page

        merged_opts = {**(pending.get("ctx_opts", {}) if pending else {}), **context_opts}
        is_cloak = getattr(self.provider, "kind", "") == "cloakbrowser"
        if not is_cloak and not getattr(self.provider, "preserves_user_viewport", False):
            merged_opts.setdefault("viewport", {"width": 1440, "height": 900})
        if self.explicit_direct_proxy and "proxy" not in merged_opts:
            merged_opts["proxy"] = None
        if is_cloak:
            if self.pending_fingerprint_config is not None and "fingerprint_config" not in merged_opts:
                merged_opts["fingerprint_config"] = self.pending_fingerprint_config
            if self.active_browser_proxy is not None and "proxy_spec" not in merged_opts:
                merged_opts["proxy_spec"] = self.active_browser_proxy
            if self._cloak_profile_dir is not None and "custom_profile_dir" not in merged_opts:
                merged_opts["custom_profile_dir"] = self._cloak_profile_dir
            if self._cloak_profile_name is not None and "profile_name" not in merged_opts:
                merged_opts["profile_name"] = self._cloak_profile_name
            if self._pending_force_geoip_refresh and "force_geoip_refresh" not in merged_opts:
                merged_opts["force_geoip_refresh"] = True
                self._pending_force_geoip_refresh = False
        self.context = await self.provider.new_context(**merged_opts)
        self.active_fingerprint = getattr(self.provider, "active_fingerprint", None)
        if getattr(self.provider, "reuse_existing_blank_page", False) and self.context.pages:
            page = self.context.pages[0]
            vp = merged_opts.get("viewport")
            if isinstance(vp, dict) and not merged_opts.get("no_viewport") and not self._is_cloak_native_viewport():
                with suppress(Exception):
                    await page.set_viewport_size(vp)
        else:
            page = await self.context.new_page()
        self.push_page(page)
        self._started = True
        if pending is not None:
            self._pending_browser_config = None
            await self.apply_browser_config(page, pending)
        return page

    async def _stop_proxy_bridge(self) -> None:
        if self._active_proxy_bridge is not None:
            bridge, self._active_proxy_bridge = self._active_proxy_bridge, None
            await bridge.close()

    async def resolve_playwright_proxy(self, spec: ProxySpec | None) -> dict[str, str] | None:
        await self._stop_proxy_bridge()
        if spec is None:
            return None
        if needs_local_socks_bridge(spec):
            bridge = LocalProxyBridge(spec)
            local_url = await bridge.start()
            self._active_proxy_bridge = bridge
            pw_cfg: dict[str, str] = {"server": local_url}
            if spec.bypass:
                pw_cfg["bypass"] = spec.bypass
            return pw_cfg
        return proxy_spec_to_playwright_dict(spec)

    def next_rotation_index(self, bucket_key: str, pool_size: int) -> int:
        if pool_size <= 0:
            return 0
        idx = self._rotate_cursors.get(bucket_key, 0) % pool_size
        self._rotate_cursors[bucket_key] = idx + 1
        return idx

    async def switch_proxy(
        self,
        spec: ProxySpec | None,
        *,
        apply_scope: str = "all",
        preserve_state: bool = True,
        reopen_url: bool = False,
        sync_timezone: bool = False,
        fingerprint_override: dict[str, Any] | None = None,
        force_geoip_refresh: bool | None = None,
    ) -> dict[str, Any]:
        scope_norm = apply_scope if apply_scope in ("all", "http_only", "browser_only") else "all"
        if (
            scope_norm in ("all", "browser_only")
            and spec is not None
            and not getattr(self.provider, "supports_proxy_override", True)
        ):
            raise RuntimeError("当前使用「GeeFox 插件连接」操控本机真实浏览器，沿用浏览器自身网络环境，不支持动态切换代理。")
        if scope_norm in ("all", "http_only"):
            self.active_http_proxy = spec
        context_restarted = False
        process_restarted = False
        is_cloak = getattr(self.provider, "kind", "") == "cloakbrowser"
        effective_refresh = sync_timezone if force_geoip_refresh is None else bool(force_geoip_refresh)

        if is_cloak and fingerprint_override:
            self.pending_fingerprint_config = _merge_pending_fingerprint(
                self.pending_fingerprint_config, fingerprint_override
            )

        if scope_norm in ("all", "browser_only"):
            self.active_browser_proxy = spec
            self.explicit_direct_proxy = spec is None
            pw_proxy = await self.resolve_playwright_proxy(spec)

            if not self._started or self.context is None:
                pending = self._pending_browser_config or {
                    "ctx_opts": {}, "headers": {}, "cookies": [], "blocked_types": set(), "viewport": None,
                }
                ctx_opts = dict(pending.get("ctx_opts") or {})
                if pw_proxy is not None:
                    ctx_opts["proxy"] = pw_proxy
                else:
                    ctx_opts["proxy"] = None
                if is_cloak and effective_refresh:
                    ctx_opts.pop("timezone_id", None)
                    ctx_opts.pop("locale", None)
                elif not is_cloak and sync_timezone and spec is not None and spec.timezone:
                    ctx_opts["timezone_id"] = spec.timezone
                if is_cloak and effective_refresh:
                    self._pending_force_geoip_refresh = True
                pending["ctx_opts"] = ctx_opts
                self._pending_browser_config = pending
            else:
                prev_url = ""
                with suppress(RuntimeError):
                    cur = self.current_page.url
                    if cur and cur.startswith(("http://", "https://")):
                        prev_url = cur
                saved_storage: dict[str, Any] | None = None
                if preserve_state:
                    with suppress(Exception):
                        saved_storage = await self.context.storage_state(indexed_db=True)

                old_ctx = self.context
                old_pending = dict(self._pending_browser_config or {})
                ctx_opts = dict(old_pending.get("ctx_opts") or {})
                if not is_cloak:
                    ctx_opts.setdefault("viewport", {"width": 1440, "height": 900})
                ctx_opts["proxy"] = pw_proxy
                if is_cloak and effective_refresh:
                    ctx_opts.pop("timezone_id", None)
                    ctx_opts.pop("locale", None)
                elif not is_cloak and sync_timezone and spec is not None and spec.timezone:
                    ctx_opts["timezone_id"] = spec.timezone
                if saved_storage is not None:
                    ctx_opts["storage_state"] = saved_storage

                for p in list(self._page_stack):
                    if not p.is_closed():
                        with suppress(Exception):
                            await p.close()
                self._page_stack.clear()
                self._owned_pages.clear()
                self._retained_pages.clear()

                if is_cloak:
                    ctx_opts["proxy_spec"] = spec
                    ctx_opts["force_geoip_refresh"] = effective_refresh
                    if self.pending_fingerprint_config is not None:
                        ctx_opts["fingerprint_config"] = self.pending_fingerprint_config
                    if self._cloak_profile_dir is not None:
                        ctx_opts["custom_profile_dir"] = self._cloak_profile_dir
                    if self._cloak_profile_name is not None:
                        ctx_opts["profile_name"] = self._cloak_profile_name
                    self.context = await self.provider.recreate_browser(old_ctx, **ctx_opts)
                    self.active_fingerprint = getattr(self.provider, "active_fingerprint", None)
                    process_restarted = True
                else:
                    if spec is not None:
                        ctx_opts["proxy_spec"] = spec
                    self.context = await self.provider.recreate_context(old_ctx, **ctx_opts)
                if getattr(self.provider, "reuse_existing_blank_page", False) and self.context.pages:
                    new_page = self.context.pages[0]
                else:
                    new_page = await self.context.new_page()
                self.push_page(new_page)
                self.browser_revision += 1
                context_restarted = True

                reapply = {
                    "headers": old_pending.get("headers") or {},
                    "blocked_types": old_pending.get("blocked_types") or set(),
                    "viewport": old_pending.get("viewport"),
                }
                if any(reapply.values()):
                    with suppress(Exception):
                        await self.apply_browser_config(new_page, reapply)
                if reopen_url and prev_url:
                    with suppress(Exception):
                        await new_page.goto(prev_url, wait_until="domcontentloaded", timeout=15000)

        fp = self.active_fingerprint or {}
        summary = (
            spec.to_summary_dict()
            if spec is not None
            else {
                "id": None, "name": "直连", "protocol": "direct", "host": "", "port": 0,
                "countryCode": None, "timezone": None, "exitIp": None,
            }
        )
        if not summary.get("exitIp") and fp.get("exitIp"):
            summary["exitIp"] = fp.get("exitIp")
        if not summary.get("countryCode") and fp.get("countryCode"):
            summary["countryCode"] = fp.get("countryCode")
        if not summary.get("timezone") and fp.get("timezone"):
            summary["timezone"] = fp.get("timezone")
        return {
            "switched": True,
            "contextRestarted": context_restarted,
            "processRestarted": process_restarted,
            "fingerprintSeed": fp.get("seed"),
            "locale": fp.get("locale") or "",
            "webrtcIp": fp.get("webrtcIp") or "",
            **summary,
        }

    async def recreate_cloak_identity(
        self,
        *,
        fingerprint_override: dict[str, Any] | None = None,
        proxy_spec: ProxySpec | None | Any = _UNSET,
        force_geoip_refresh: bool = False,
        preserve_state: bool = False,
        reopen_url: bool = False,
        custom_profile_dir: Path | str | None = None,
        profile_name: str | None = None,
        clear_bound_profile: bool = False,
    ) -> dict[str, Any]:
        """Restart or start CloakBrowser with updated identity/fingerprint/GeoIP flags."""
        if not getattr(self.provider, "supports_cloak_fingerprint", True):
            raise RuntimeError("当前使用「GeeFox 插件连接」操控本机真实浏览器，不支持 CloakBrowser 指纹伪装，请切换至 CloakBrowser 运行环境。")
        if fingerprint_override is not None:
            self.pending_fingerprint_config = _merge_pending_fingerprint(
                self.pending_fingerprint_config, fingerprint_override
            )
        if clear_bound_profile:
            self._cloak_profile_dir = None
            self._cloak_profile_name = None
        if custom_profile_dir is not None:
            self._cloak_profile_dir = Path(custom_profile_dir).expanduser().resolve()
        if profile_name is not None:
            self._cloak_profile_name = profile_name

        if proxy_spec is not _UNSET:
            self.active_http_proxy = proxy_spec
            self.active_browser_proxy = proxy_spec
            self.explicit_direct_proxy = proxy_spec is None

        if not self._started or self.context is None:
            if force_geoip_refresh:
                self._pending_force_geoip_refresh = True
                if self._pending_browser_config is not None:
                    pending = dict(self._pending_browser_config)
                    pending_ctx = dict(pending.get("ctx_opts") or {})
                    pending_ctx.pop("timezone_id", None)
                    pending_ctx.pop("locale", None)
                    pending["ctx_opts"] = pending_ctx
                    self._pending_browser_config = pending
            if self.active_browser_proxy is not None:
                pw_proxy = await self.resolve_playwright_proxy(self.active_browser_proxy)
                pending = self._pending_browser_config or {
                    "ctx_opts": {}, "headers": {}, "cookies": [], "blocked_types": set(), "viewport": None,
                }
                pending_ctx = dict(pending.get("ctx_opts") or {})
                pending_ctx["proxy"] = pw_proxy
                if force_geoip_refresh:
                    pending_ctx.pop("timezone_id", None)
                    pending_ctx.pop("locale", None)
                pending["ctx_opts"] = pending_ctx
                self._pending_browser_config = pending
            await self.ensure_started()
            return {
                "processRestarted": False,
                "fingerprint": self.active_fingerprint,
            }

        prev_url = ""
        with suppress(RuntimeError):
            cur = self.current_page.url
            if cur and cur.startswith(("http://", "https://")):
                prev_url = cur
        saved_storage: dict[str, Any] | None = None
        if preserve_state:
            with suppress(Exception):
                saved_storage = await self.context.storage_state(indexed_db=True)

        for p in list(self._page_stack):
            if not p.is_closed():
                with suppress(Exception):
                    await asyncio.wait_for(p.close(), timeout=3.0)
        self._page_stack.clear()
        self._owned_pages.clear()
        self._retained_pages.clear()

        old_ctx = self.context
        old_pending = dict(self._pending_browser_config or {})
        ctx_opts = dict(old_pending.get("ctx_opts") or {})
        if self.active_browser_proxy is not None:
            pw_proxy = await self.resolve_playwright_proxy(self.active_browser_proxy)
            if pw_proxy is not None:
                ctx_opts["proxy"] = pw_proxy
        elif self.explicit_direct_proxy:
            ctx_opts["proxy"] = None
        if force_geoip_refresh:
            ctx_opts.pop("timezone_id", None)
            ctx_opts.pop("locale", None)
        if saved_storage is not None:
            ctx_opts["storage_state"] = saved_storage

        if self.active_browser_proxy is not None:
            ctx_opts["proxy_spec"] = self.active_browser_proxy
        ctx_opts["force_geoip_refresh"] = force_geoip_refresh
        if self.pending_fingerprint_config is not None:
            ctx_opts["fingerprint_config"] = self.pending_fingerprint_config
        if self._cloak_profile_dir is not None:
            ctx_opts["custom_profile_dir"] = self._cloak_profile_dir
        if self._cloak_profile_name is not None:
            ctx_opts["profile_name"] = self._cloak_profile_name

        self.context = await self.provider.recreate_browser(old_ctx, **ctx_opts)
        self.active_fingerprint = getattr(self.provider, "active_fingerprint", None)
        if getattr(self.provider, "reuse_existing_blank_page", False) and self.context.pages:
            new_page = self.context.pages[0]
        else:
            new_page = await self.context.new_page()
        self.push_page(new_page)
        self.browser_revision += 1

        reapply = {
            "headers": old_pending.get("headers") or {},
            "blocked_types": old_pending.get("blocked_types") or set(),
            "viewport": old_pending.get("viewport"),
        }
        if any(reapply.values()):
            with suppress(Exception):
                await self.apply_browser_config(new_page, reapply)
        if reopen_url and prev_url:
            with suppress(Exception):
                await new_page.goto(prev_url, wait_until="domcontentloaded", timeout=15000)

        return {
            "processRestarted": True,
            "fingerprint": self.active_fingerprint,
        }

    @property
    def current_page(self) -> Page:
        if self._active_page is not None and not self._active_page.is_closed() and self._active_page in self._page_stack:
            return self._active_page
        for p in reversed(self._page_stack):
            if not p.is_closed():
                self._active_page = p
                return p
        raise RuntimeError("No active Page available in BrowserSession.")

    def push_page(self, page: Page) -> None:
        self.track_page(page)
        self._attach_page_listeners(page)
        if page not in self._page_stack:
            self._page_stack.append(page)
        self._active_page = page

    def list_open_pages(self) -> list[Page]:
        self._page_stack = [p for p in self._page_stack if not p.is_closed()]
        return list(self._page_stack)

    async def new_tab(self, url: str | None = None, *, wait_until: str = "domcontentloaded", timeout_ms: int = 30000) -> dict[str, Any]:
        await self.ensure_started()
        assert self.context is not None
        page = await self.context.new_page()
        self.push_page(page)
        if url:
            target_url = url if url.startswith(("http://", "https://", "file://", "about:")) else f"https://{url}"
            await page.goto(target_url, wait_until=wait_until, timeout=timeout_ms)  # type: ignore[arg-type]
        pages = self.list_open_pages()
        idx = pages.index(page) if page in pages else len(pages) - 1
        self.browser_revision += 1
        return {"index": idx, "url": page.url}

    async def switch_tab(self, index: int) -> Page:
        await self.ensure_started()
        pages = self.list_open_pages()
        if not pages:
            raise RuntimeError("没有可切换的标签页。")
        idx = int(index)
        if idx < 0:
            idx += len(pages)
        if not (0 <= idx < len(pages)):
            raise ValueError(f"标签页索引 {index} 超出范围（当前共 {len(pages)} 个标签页）。")
        target = pages[idx]
        self._active_page = target
        with suppress(Exception):
            await target.bring_to_front()
        self.browser_revision += 1
        return target

    async def close_tab(self) -> dict[str, Any]:
        pages = self.list_open_pages()
        if not pages:
            return {"closed": False, "remaining": 0}
        cur = self.current_page
        idx = pages.index(cur) if cur in pages else len(pages) - 1
        self._page_stack = [p for p in self._page_stack if p is not cur]
        if not cur.is_closed():
            with suppress(Exception):
                await cur.close()
        remaining = self.list_open_pages()
        if remaining:
            next_idx = min(idx, len(remaining) - 1)
            self._active_page = remaining[next_idx]
            with suppress(Exception):
                await self._active_page.bring_to_front()
        else:
            self._active_page = None
        self.browser_revision += 1
        return {"closed": True, "remaining": len(remaining)}

    def track_page(self, page: Page) -> None:
        if page.is_closed() or page in self._owned_pages:
            return
        self._owned_pages.add(page)
        def forget(_: Page) -> None:
            self._owned_pages.discard(page)
            self._retained_pages.discard(page)

        page.once("close", forget)
        page.on("popup", self.track_page)

    @property
    def page_version(self) -> str:
        return self.page_version_for(self.current_page)

    def page_version_for(self, page: Page) -> str:
        return f"{self.generation}:{getattr(page, '_geefox_document_version', '')}"

    async def preview_navigation(self) -> dict[str, Any]:
        page = self.current_page
        state = {"url": page.url, "pageVersion": self.page_version_for(page),
                 "canGoBack": None, "canGoForward": None, "supportsPointerDrag": True}
        with suppress(PlaywrightError, TimeoutError):
            cdp = await asyncio.wait_for(page.context.new_cdp_session(page), timeout=1)
            try:
                history = await asyncio.wait_for(cdp.send("Page.getNavigationHistory"), timeout=1)
                index = history["currentIndex"]
                state.update(canGoBack=index > 0 or len(self._page_stack) > 1,
                             canGoForward=index < len(history["entries"]) - 1)
            finally:
                await asyncio.wait_for(cdp.detach(), timeout=1)
        return state

    async def close_pages(self, pages: set[Page] | None = None) -> None:
        targets = self._owned_pages.copy() if pages is None else pages
        await asyncio.gather(*(page.close() for page in targets if not page.is_closed()), return_exceptions=True)

    @asynccontextmanager
    async def temporary_pages(self):
        existing = self._owned_pages.union(self._page_stack)
        try:
            yield
        finally:
            await self.close_pages(self._owned_pages - existing - self._retained_pages - set(self._page_stack))

    def transfer_retained_pages_to(self, session: BrowserSession) -> None:
        for page in self._retained_pages.copy():
            page.remove_listener("popup", self.track_page)
            session.track_page(page)
            session._retained_pages.add(page)
            self._owned_pages.discard(page)
            self._retained_pages.discard(page)

    async def pop_page(self, close_tab: bool = True) -> None:
        if len(self._page_stack) <= 1:
            return
        top = self._page_stack.pop()
        self._active_page = self._page_stack[-1] if self._page_stack else None
        if not close_tab and not top.is_closed():
            self._retained_pages.add(top)
        if close_tab and not top.is_closed():
            try:
                await top.close()
            except Exception:
                pass

    def register_network_tap(
        self,
        tap_name: str,
        url_pattern: str,
        *,
        methods: list[str] | None = None,
        json_only: bool = False,
        max_items: int = 200,
    ) -> NetworkTapBuffer:
        buf = NetworkTapBuffer(
            tap_name=tap_name,
            url_pattern=url_pattern,
            max_items=max_items,
            methods=methods,
            json_only=json_only,
        )
        self.network_taps[tap_name] = buf
        return buf

    def unregister_network_tap(self, tap_name: str) -> bool:
        return self.network_taps.pop(tap_name, None) is not None

    def _attach_page_listeners(self, page: Page) -> None:
        if getattr(page, "_geefox_listeners_attached", False):
            return
        setattr(page, "_geefox_listeners_attached", True)
        setattr(page, "_geefox_document_version", uuid.uuid4().hex)
        def _on_navigation(frame: Any) -> None:
            if frame == page.main_frame:
                self.browser_revision += 1
                setattr(page, "_geefox_document_version", uuid.uuid4().hex)

        page.on("framenavigated", _on_navigation)

        def on_popup(popup: Page) -> None:
            armed = self._preview_popup
            if armed and armed[:2] == (page, self.page_version_for(page)) and time.monotonic() <= armed[2]:
                if not popup.is_closed() and not self._preview_sources and not page.is_closed() and self.current_page is page:
                    self._preview_popup = None
                    self.push_page(popup)

        page.on("popup", on_popup)

        def _on_console(msg: Any) -> None:
            with suppress(Exception):
                if getattr(msg, "type", None) == "error":
                    self._recent_console_errors.append(str(msg.text)[:200])

        def _on_pageerror(err: Any) -> None:
            with suppress(Exception):
                self._recent_console_errors.append(str(err)[:200])

        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)

        async def _on_response(resp: Response) -> None:
            try:
                req = resp.request
                with suppress(Exception):
                    if req.is_navigation_request() and resp.frame == page.main_frame:
                        self._last_main_status = resp.status
                rtype = req.resource_type
                url = resp.url
                req_method = str(req.method or "GET").upper()
                content_type = (resp.headers.get("content-type") or "").lower()

                is_api_candidate = rtype in ("xhr", "fetch") or "application/json" in content_type
                matching_taps = [
                    tap
                    for tap in self.network_taps.values()
                    if matches_url_pattern(url, tap.url_pattern)
                    and (tap.methods is None or req_method in tap.methods)
                ]
                if not is_api_candidate and not matching_taps:
                    return

                parsed_body: Any = None
                is_json_body = False
                if "json" in content_type:
                    try:
                        parsed_body = await resp.json()
                        is_json_body = True
                    except Exception:
                        parsed_body = await resp.text()
                elif matching_taps:
                    try:
                        text_val = await resp.text()
                        try:
                            parsed_body = json.loads(text_val)
                            is_json_body = True
                        except Exception:
                            parsed_body = text_val
                    except Exception:
                        parsed_body = None

                raw_post: str | None = None
                with suppress(Exception):
                    raw_post = req.post_data
                safe_headers: dict[str, str] = {}
                with suppress(Exception):
                    safe_headers = {
                        str(k).lower(): str(v)[:200]
                        for k, v in (req.headers or {}).items()
                        if str(k).lower() in _SAFE_REQ_HEADERS
                    }
                safe_resp_headers = sanitize_http_headers(resp.headers)

                entry = {
                    "url": url,
                    "method": req_method,
                    "status": resp.status,
                    "contentType": content_type,
                    "headers": safe_resp_headers,
                    "body": parsed_body,
                    "postData": _redact_post_data(raw_post),
                    "requestHeaders": safe_headers,
                    "timestamp": utc_now_iso(),
                }
                if is_api_candidate and parsed_body is not None:
                    self.recent_api_log.append(entry)
                for tap in matching_taps:
                    if tap.json_only and not is_json_body:
                        continue
                    tap.push(entry)
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(_on_response(r)))

    async def capture_viewport_base64(self, quality: int = 72) -> str | None:
        try:
            data = await self.capture_page(self.current_page, quality, live=False)
            return base64.b64encode(data).decode("ascii") if data else None
        except RuntimeError:
            return None

    @staticmethod
    async def capture_page(page: Page, quality: int, *, live: bool) -> bytes | None:
        try:
            return await page.screenshot(
                type="jpeg", quality=quality, animations="allow" if live else "disabled",
                scale="css", timeout=2600 if live else 5000,
            )
        except Exception:
            return None

    def share_preview_with(self, worker: BrowserSession) -> None:
        worker._preview_sources = self._preview_sources

    def override_preview_source(self, run_id: str, source: BrowserSession) -> BrowserSession | None:
        prev = self._preview_sources.get(run_id)
        if run_id in self._preview_sources or prev is not None:
            self._preview_sources[run_id] = source
        return prev

    def restore_preview_source(self, run_id: str, previous: BrowserSession | None) -> None:
        if previous is not None:
            self._preview_sources[run_id] = previous
        else:
            self._preview_sources.pop(run_id, None)

    async def start_preview(self, run_id: str) -> None:
        await self.cancel_preview_pointer()
        self._preview_popup = None
        self._preview_sources[run_id] = self

    def mark_preview_source(self, run_id: str) -> None:
        if run_id in self._preview_sources:
            self._preview_sources[run_id] = self

    def clear_preview_source(self, run_id: str) -> None:
        self._preview_sources.pop(run_id, None)

    def preview_page(self) -> tuple[BrowserSession, Page] | None:
        active = list(reversed(self._preview_sources.values()))
        for source in [*active, self]:
            try:
                return source, source.current_page
            except RuntimeError:
                continue
        return None

    async def live_preview(self) -> dict[str, Any]:
        if target := self.preview_page():
            _, page = target
            frame = await self.capture_page(page, 50, live=True)
            return {"sessionId": self.session_id, "url": page.url,
                    "screenshotBase64": base64.b64encode(frame).decode("ascii") if frame else None}
        return {"sessionId": self.session_id, "url": "", "screenshotBase64": None}

    async def recon_page(
        self,
        url: str | None = None,
        wait_until: str = "domcontentloaded",
        settle_ms: int = 1200,
    ) -> dict[str, Any]:
        """Navigate (if url provided) using real Chromium, wait for hydration, and distill live DOM + APIs."""
        page = await self.ensure_started()
        if url:
            await self.cancel_preview_pointer()
            self.recent_api_log.clear()
            self._recent_console_errors.clear()
            self._last_main_status = None
            target_url = url if url.startswith(("http://", "https://", "file://")) else f"https://{url}"
            nav_resp = await page.goto(target_url, wait_until=wait_until, timeout=35000)  # type: ignore[arg-type]
            if nav_resp is not None:
                self._last_main_status = nav_resp.status
            if settle_ms > 0:
                await asyncio.sleep(settle_ms / 1000.0)

        dom_summary = await distill_live_dom(page)
        page_version = self.page_version
        screenshot_b64 = await self.capture_viewport_base64(quality=75)
        diagnostics: dict[str, Any] = {}
        try:
            diagnostics = await detect_page_diagnostics(
                page,
                main_status=self._last_main_status,
                initial_url=url,
                console_errors=list(self._recent_console_errors),
            )
        except Exception:
            diagnostics = {}

        # Summarize captured JSON APIs discovered during real page rendering
        api_endpoints: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for entry in reversed(self.recent_api_log):
            u = entry["url"]
            base_u = u.split("?")[0]
            if base_u in seen_urls:
                continue
            seen_urls.add(base_u)
            body = entry.get("body")
            shape = type(body).__name__
            top_keys = list(body.keys())[:10] if isinstance(body, dict) else []
            item_count = len(body) if isinstance(body, list) else None
            api_endpoints.append({
                "url": u,
                "method": entry["method"],
                "status": entry["status"],
                "bodyShape": shape,
                "topKeys": top_keys,
                "listLength": item_count,
                "detectedListPaths": _detect_json_list_paths(body)[:3],
                "hasPostData": bool(entry.get("postData")),
            })
            if len(api_endpoints) >= 10:
                break

        return {
            "sessionId": self.session_id,
            "dom": dom_summary,
            "capturedJsonApis": api_endpoints,
            "diagnostics": diagnostics,
            "screenshotBase64": screenshot_b64,
            "pageVersion": page_version,
        }

    async def inspect_dom(
        self,
        selector: str = "body",
        *,
        max_depth: int = 4,
        max_children: int = 12,
        max_nodes: int = 120,
        include_attributes: bool = True,
        frame_chain: list[str] | None = None,
    ) -> dict[str, Any]:
        page = await self.ensure_started()
        return await inspect_dom_subtree(
            page,
            selector=selector,
            max_depth=max_depth,
            max_children=max_children,
            max_nodes=max_nodes,
            include_attributes=include_attributes,
            frame_chain=frame_chain,
        )

    def inspect_captured_apis(
        self,
        url_pattern: str = "",
        *,
        include_sample: bool = True,
        limit: int = 5,
    ) -> dict[str, Any]:
        clamped_limit = min(10, max(1, int(limit)))
        pattern = (url_pattern or "").strip()
        apis: list[dict[str, Any]] = []
        seen_bases: set[str] = set()
        for entry in reversed(self.recent_api_log):
            url = str(entry.get("url") or "")
            if pattern and not matches_url_pattern(url, pattern):
                continue
            if not pattern:
                base_u = url.split("?")[0]
                if base_u in seen_bases:
                    continue
                seen_bases.add(base_u)

            body = entry.get("body")
            parsed_url = urlsplit(url)
            q_pairs = parse_qsl(parsed_url.query, keep_blank_values=True)
            query_params = {k: str(v)[:120] for k, v in q_pairs[:15]}

            item: dict[str, Any] = {
                "url": url,
                "method": entry.get("method"),
                "status": entry.get("status"),
                "contentType": entry.get("contentType"),
                "timestamp": entry.get("timestamp"),
                "queryParams": query_params,
                "schema": _infer_json_schema(body, depth=3),
                "detectedListPaths": _detect_json_list_paths(body, max_depth=4),
            }
            if entry.get("postData"):
                item["postDataPreview"] = entry["postData"]
            if entry.get("requestHeaders"):
                item["requestHeaders"] = entry["requestHeaders"]
            if include_sample:
                item["sampleBody"] = sample_value(body, depth=4)
            apis.append(item)
            if len(apis) >= clamped_limit:
                break

        return {
            "ok": True,
            "totalCaptured": len(self.recent_api_log),
            "matchedCount": len(apis),
            "apis": apis,
        }

    async def interact_probe(
        self,
        *,
        action_type: str,
        strategy: str = "css",
        selector: str = "",
        role_name: str = "",
        has_text: str = "",
        text: str = "",
        press_enter: bool = False,
        url: str = "",
        wait_ms: int = 1000,
        frame_chain: list[str] | None = None,
    ) -> dict[str, Any]:
        page = await self.ensure_started()
        prev_url = page.url
        existing_pages = set(self.context.pages) if self.context is not None else set()
        opened_new_tab = False
        detail: dict[str, Any] = {}

        def _loc_spec(*, nth: str = "first") -> dict[str, Any]:
            return {
                "strategy": strategy or "css",
                "selector": selector,
                "roleName": role_name,
                "hasText": has_text,
                "frameChain": list(frame_chain or []),
                "nth": nth,
            }

        try:
            action = (action_type or "click").strip()
            if action == "goto":
                if not url.strip():
                    raise ValueError("actionType='goto' 需要提供 url。")
                target = url.strip()
                if not target.startswith(("http://", "https://", "file://")):
                    target = f"https://{target}"
                self._last_main_status = None
                nav_resp = await page.goto(target, wait_until="domcontentloaded", timeout=25000)
                if nav_resp is not None:
                    self._last_main_status = nav_resp.status
            elif action == "goBack":
                if len(self._page_stack) > 1:
                    await self.pop_page(close_tab=True)
                    page = self.current_page
                    detail["closedTab"] = True
                else:
                    await page.go_back(wait_until="domcontentloaded", timeout=10000)
            elif action == "scrollBottom":
                before_h = await page.evaluate("() => document.documentElement.scrollHeight")
                for _ in range(3):
                    await page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
                    await asyncio.sleep(0.45)
                after_h = await page.evaluate("() => document.documentElement.scrollHeight")
                detail["scrollHeightBefore"] = before_h
                detail["scrollHeightAfter"] = after_h
            elif action == "removeOverlay":
                loc, _ = await resolve_smart_locator(page, _loc_spec(nth="all"), apply_nth=False)
                removed = await loc.evaluate_all("els => { els.forEach(el => el.remove()); return els.length; }")
                detail["removedCount"] = int(removed or 0)
            elif action == "click":
                loc, _ = await resolve_smart_locator(page, _loc_spec(nth="first"))
                await loc.click(timeout=10000)
                if self.context is not None:
                    new_pages = [p for p in self.context.pages if p not in existing_pages and not p.is_closed()]
                    if not new_pages and page.url == prev_url:
                        with suppress(Exception):
                            popup = await self.context.wait_for_event("page", timeout=500)
                            if popup and not popup.is_closed():
                                new_pages = [popup]
                    if new_pages:
                        popup_page = new_pages[-1]
                        with suppress(Exception):
                            await popup_page.wait_for_load_state("domcontentloaded", timeout=10000)
                        self.push_page(popup_page)
                        page = self.current_page
                        opened_new_tab = True
            elif action == "fill":
                loc, _ = await resolve_smart_locator(page, _loc_spec(nth="first"))
                await loc.fill(text, timeout=10000)
                if press_enter:
                    await loc.press("Enter", timeout=10000)
                    await asyncio.sleep(min(max(int(wait_ms), 300), 3000) / 1000.0)
            elif action == "press":
                key_name = text.strip() or "Enter"
                if selector.strip():
                    loc, _ = await resolve_smart_locator(page, _loc_spec(nth="first"))
                    await loc.press(key_name, timeout=10000)
                else:
                    await page.keyboard.press(key_name)
            elif action == "hover":
                loc, _ = await resolve_smart_locator(page, _loc_spec(nth="first"))
                await loc.hover(timeout=10000)
            elif action == "waitFor":
                ms = min(max(int(wait_ms), 100), 15000)
                if selector.strip():
                    loc, _ = await resolve_smart_locator(page, _loc_spec(nth="first"))
                    await loc.wait_for(state="visible", timeout=max(ms, 1000))
                else:
                    await asyncio.sleep(ms / 1000.0)
            else:
                raise ValueError(f"不支持的交互动作: {action}")
        except Exception as exc:
            current_url = prev_url
            with suppress(RuntimeError):
                current_url = self.current_page.url
            return {
                "ok": False,
                "actionType": action_type,
                "error": str(exc),
                "previousUrl": prev_url,
                "currentUrl": current_url,
                "urlChanged": current_url != prev_url,
                "openedNewTab": False,
            }

        current_url = prev_url
        with suppress(RuntimeError):
            current_url = self.current_page.url
        return {
            "ok": True,
            "actionType": action_type,
            "previousUrl": prev_url,
            "currentUrl": current_url,
            "urlChanged": current_url != prev_url,
            "openedNewTab": opened_new_tab,
            **detail,
        }

    async def test_locator(
        self,
        locator_spec: dict[str, Any],
        capture_screenshot: bool = True,
    ) -> LocatorTestResult:
        page = await self.ensure_started()
        return await test_and_highlight_locator(page, locator_spec, capture_screenshot=capture_screenshot)

    async def pick_element(
        self, x: float, y: float, *, include_attributes: bool = False,
        collection: bool = False, relative_to: str | None = None, relative_frame_chain: list[str] | None = None,
        relative_strategy: str = "css",
        discover: bool = False,
        navigation: list[int | str] | None = None,
    ) -> dict[str, Any] | None:
        page = await self.ensure_started()
        return await pick_element_at_point(
            page, x, y, include_attributes=include_attributes, collection=collection,
            relative_to=relative_to, relative_frame_chain=relative_frame_chain, relative_strategy=relative_strategy,
            navigation=navigation, discover=discover,
        )

    async def perform_preview_action(
        self, action: str, x: float, y: float, dx: float, dy: float, *,
        inputs: list[tuple[Literal["key", "text"], str]] | None = None,
        gesture_id: str | None = None,
    ) -> None:
        press = self._preview_press
        if action in ("up", "cancel"):
            if press and press.gesture_id == gesture_id:
                if action == "up" and not press.page.is_closed() and self.current_page is press.page \
                        and self.page_version_for(press.page) == press.version:
                    await self._finish_preview_pointer((x, y))
                else:
                    await self.cancel_preview_pointer()
            return
        page = await self.ensure_started()
        if action == "move":
            if press:
                if press.gesture_id == gesture_id and press.page is page and press.version == self.page_version_for(page):
                    await page.mouse.move(x, y)
                    press.point = x, y
            elif not gesture_id:
                await page.mouse.move(x, y)
            return
        if action == "leave":
            if not press:
                await page.mouse.move(-1, -1)
            return
        if action == "down" and gesture_id:
            await self.cancel_preview_pointer()
            version = self.page_version_for(page)
            await page.mouse.move(x, y)
            self._preview_popup = (page, version, time.monotonic() + 1)
            self._preview_press = PreviewPress(gesture_id, page, version, (x, y))
            try:
                await page.mouse.down()
            except PlaywrightError:
                await self.cancel_preview_pointer()
                raise
            return
        if action in ("back", "forward", "home", "reload"):
            await self.cancel_preview_pointer()
            self._preview_popup = None
            if action == "home":
                if page.url != "about:blank":
                    await page.goto("about:blank", wait_until="commit", timeout=8000)
            elif action == "reload":
                await page.reload(wait_until="commit", timeout=15000)
            elif action == "forward":
                await page.go_forward(wait_until="commit", timeout=8000)
            else:
                version = self.page_version_for(page)
                await page.go_back(wait_until="commit", timeout=8000)
                if len(self._page_stack) > 1 and self.page_version_for(page) == version:
                    await self.pop_page()
            return
        if action == "scroll":
            if not press:
                await page.mouse.move(x, y)
            await page.mouse.wheel(dx, dy)
            return
        if action == "keyboard":
            for kind, value in inputs or []:
                if kind == "key":
                    if value.split("+")[-1] in ("Enter", "Space"):
                        self._preview_popup = (page, self.page_version_for(page), time.monotonic() + 1)
                    await page.keyboard.press(value)
                else:
                    await page.keyboard.insert_text(value)
        elif action == "click":
            await self.cancel_preview_pointer()
            self._preview_popup = (page, self.page_version_for(page), time.monotonic() + 1)
            await page.mouse.click(x, y)

    async def _finish_preview_pointer(self, point: tuple[float, float] | None) -> None:
        press, self._preview_press = self._preview_press, None
        if not press or press.page.is_closed():
            return

        page = press.page
        try:
            target = point if point is not None else (-1, -1)
            if target != press.point:
                await page.mouse.move(*target)
            if point is not None:
                self._preview_popup = (page, press.version, time.monotonic() + 1)
        finally:
            if not page.is_closed():
                await page.mouse.up()

    async def cancel_preview_pointer(self) -> None:
        if self._preview_press:
            self._preview_popup = None
            with suppress(PlaywrightError):
                await self._finish_preview_pointer(None)

    async def close(self) -> None:
        if self.context and self.provider.owns_context(self.context):
            try:
                await self.context.close()
            except Exception:
                pass
        else:
            await self.close_pages()
        self.context = None
        await self._stop_proxy_bridge()
        await self.provider.close()
        self._page_stack.clear()
        self._active_page = None
        self._started = False
        self._browser_disabled = False
        self._pending_browser_config = None
        self.active_http_proxy = None
        self.active_browser_proxy = None
        self.explicit_direct_proxy = False
        self.awaiting_human = False
        self.active_fingerprint = None
        self.pending_fingerprint_config = None
        self._cloak_profile_dir = None
        self._cloak_profile_name = None
        self._pending_force_geoip_refresh = False
        self._last_main_status = None
        self._recent_console_errors.clear()
