"""Async HTTP client talking to the standalone Product Hub Web backend."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

import httpx


DEFAULT_BACKEND_URL = "http://127.0.0.1:8765"
_UNRESOLVED_PLACEHOLDER_RE = re.compile(r"\$\{[^}]*\}")
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CSRF_COOKIE_NAME = "ph_csrf_token"
_CSRF_HEADER_NAME = "X-Product-Hub-CSRF"
_CSRF_RETRY_CODES = frozenset({"csrf_token_invalid", "csrf_subject_mismatch"})


def _get_cookie_value(cookies: httpx.Cookies, name: str) -> str | None:
    value: str | None = None
    for cookie in cookies.jar:
        if cookie.name == name:
            value = cookie.value
    return value


def _set_single_cookie(cookies: httpx.Cookies, name: str, value: str) -> None:
    cookies.delete(name)
    cookies.set(name, value)


def _extract_csrf_error_code(resp: httpx.Response) -> str | None:
    if resp.status_code != 403:
        return None
    try:
        payload = resp.json()
    except Exception:
        return None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, dict):
            code = detail.get("code")
            if isinstance(code, str):
                return code
    return None


def _clean_configured_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or _UNRESOLVED_PLACEHOLDER_RE.search(val):
        return None
    return val.rstrip("/")


def _load_shared_config() -> dict[str, Any]:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    cfg_path = base / "product-hub" / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def resolve_backend_url(explicit_url: str | None = None) -> str:
    """Resolve Product Hub backend URL: explicit > valid env PRODUCT_HUB_URL > config.json 'url' > default."""
    for candidate in (
        explicit_url,
        os.environ.get("PRODUCT_HUB_URL"),
        _load_shared_config().get("url"),
    ):
        cleaned = _clean_configured_url(candidate if isinstance(candidate, str) else None)
        if cleaned:
            return cleaned
    return DEFAULT_BACKEND_URL


class ProductHubApiError(RuntimeError):
    """Structured error raised when the Product Hub backend returns non-2xx."""

    def __init__(self, status_code: int, detail: str, url: str = "") -> None:
        self.status_code = status_code
        self.detail = detail
        self.url = url
        super().__init__(f"Product Hub API error (HTTP {status_code}): {detail}")


class ProductHubClient:
    """Thin async client for Product Hub `/desktop/*` and actuator endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        auto_csrf: bool = True,
    ) -> None:
        self._explicit_base_url = _clean_configured_url(base_url)
        self.timeout = timeout
        self._transport = transport
        self._auto_csrf = auto_csrf
        self._csrf_token: str | None = None

    @property
    def base_url(self) -> str:
        return resolve_backend_url(self._explicit_base_url)

    def _make_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": timeout if timeout is not None else self.timeout,
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _fetch_csrf_token(self, client: httpx.AsyncClient) -> str | None:
        for endpoint in ("/desktop/csrf-token", "/desktop/product-intel/csrf-token"):
            resp = await client.get(endpoint)
            if resp.status_code == 404:
                continue
            if not resp.is_success:
                return None
            token = _get_cookie_value(resp.cookies, _CSRF_COOKIE_NAME) or _get_cookie_value(
                client.cookies, _CSRF_COOKIE_NAME
            )
            if not token:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("csrfToken"), str):
                        token = payload["csrfToken"]
                except Exception:
                    token = None
            if token:
                self._csrf_token = token
                return token
            return None
        return None

    async def _send_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        upper_method = method.upper()
        is_write = upper_method in _WRITE_METHODS
        async with self._make_client(timeout=timeout) as client:
            for attempt in range(2):
                req_headers: dict[str, str] = {}
                if is_write and self._auto_csrf:
                    token = self._csrf_token
                    if not token or attempt > 0:
                        token = await self._fetch_csrf_token(client)
                    if token:
                        _set_single_cookie(client.cookies, _CSRF_COOKIE_NAME, token)
                        req_headers[_CSRF_HEADER_NAME] = token
                        req_headers["X-Requested-With"] = "fetch"
                try:
                    resp = await client.request(
                        upper_method,
                        path,
                        params=params,
                        json=json_body,
                        headers=req_headers or None,
                    )
                except httpx.ConnectError as exc:
                    raise RuntimeError(
                        f"Cannot connect to Product Hub backend at {self.base_url}. "
                        "Start it first with scripts/start-web.sh or set PRODUCT_HUB_URL."
                    ) from exc
                if (
                    is_write
                    and self._auto_csrf
                    and attempt == 0
                    and _extract_csrf_error_code(resp) in _CSRF_RETRY_CODES
                ):
                    self._csrf_token = None
                    continue
                return resp
            return resp  # pragma: no cover

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        resp = await self._send_request(
            method,
            path,
            params=clean_params or None,
            json_body=json_body,
            timeout=timeout,
        )
        if not resp.is_success:
            detail = ""
            try:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("detail"):
                    detail = str(payload["detail"])
                else:
                    detail = resp.text[:500]
            except Exception:
                detail = resp.text[:500]
            raise ProductHubApiError(resp.status_code, detail or resp.reason_phrase, str(resp.url))
        if not resp.content:
            return {}
        return resp.json()

    async def request_bytes(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> tuple[bytes, dict[str, str]]:
        resp = await self._send_request(method, path, json_body=json_body, timeout=timeout)
        if not resp.is_success:
            detail = ""
            try:
                payload = resp.json()
                detail = str(payload.get("detail") or resp.text[:500])
            except Exception:
                detail = resp.text[:500]
            raise ProductHubApiError(resp.status_code, detail or resp.reason_phrase, str(resp.url))
        return resp.content, dict(resp.headers)

    # ── Shared Modules, Secret Profiles & Code Flows ─────────────────────────

    async def list_shared_modules(self) -> dict[str, Any]:
        return await self.request_json("GET", "/desktop/shared-modules")

    async def get_shared_module(self, name: str) -> dict[str, Any]:
        return await self.request_json("GET", f"/desktop/shared-modules/{name}")

    async def save_shared_module(
        self,
        name: str,
        *,
        code: str,
        description: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"code": code}
        if description is not None:
            body["description"] = description
        if expected_version is not None:
            body["expectedVersion"] = expected_version
        return await self.request_json("PUT", f"/desktop/shared-modules/{name}", json_body=body)

    async def delete_shared_module(self, name: str, *, force: bool = False) -> dict[str, Any]:
        params = {"force": "true"} if force else None
        return await self.request_json("DELETE", f"/desktop/shared-modules/{name}", params=params)

    async def list_secret_profiles(self) -> dict[str, Any]:
        return await self.request_json("GET", "/desktop/secrets")

    async def save_secret_profile(
        self,
        name: str,
        *,
        description: str | None = None,
        fields: dict[str, Any] | None = None,
        delete_fields: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": name,
            "fields": fields or {},
            "deleteFields": delete_fields or [],
        }
        if description is not None:
            body["description"] = description
        return await self.request_json("PUT", f"/desktop/secrets/{name}", json_body=body)

    async def delete_secret_profile(self, name_or_id: str) -> dict[str, Any]:
        return await self.request_json("DELETE", f"/desktop/secrets/{name_or_id}")

    async def dry_run_rule(
        self,
        rule_id: str,
        *,
        inputs: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        runtime_id: str | None = None,
        headless: bool | None = None,
        browser_mode: str | None = None,
        browser_cdp_enabled: bool | None = None,
    ) -> dict[str, Any]:
        eff_timeout = float(timeout_seconds) if timeout_seconds is not None else 300.0
        body: dict[str, Any] = {"inputs": inputs or {}, "timeoutSeconds": eff_timeout}
        if runtime_id is not None:
            body["runtimeId"] = runtime_id
        if headless is not None:
            body["headless"] = headless
        if browser_mode is not None:
            body["browserMode"] = browser_mode
        if browser_cdp_enabled is not None:
            body["browserCdpEnabled"] = browser_cdp_enabled
        return await self.request_json(
            "POST",
            f"/desktop/rules/{rule_id}/dry-run",
            json_body=body,
            timeout=max(315.0, eff_timeout + 15.0),
        )

    async def dry_run_inline_code_flow(
        self,
        workflow: dict[str, Any],
        *,
        inputs: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        runtime_id: str | None = None,
        headless: bool | None = None,
    ) -> dict[str, Any]:
        eff_timeout = float(timeout_seconds) if timeout_seconds is not None else 300.0
        body: dict[str, Any] = {
            "workflow": workflow,
            "inputs": inputs or {},
            "timeoutSeconds": eff_timeout,
        }
        if runtime_id is not None:
            body["runtimeId"] = runtime_id
        if headless is not None:
            body["headless"] = headless
        return await self.request_json(
            "POST",
            "/desktop/code-flows/dry-run",
            json_body=body,
            timeout=max(315.0, eff_timeout + 15.0),
        )

    async def recon_browser_page(
        self,
        url: str,
        *,
        runtime_id: str | None = None,
        proxy_profile: str | None = None,
        wait_until: str = "domcontentloaded",
        settle_ms: int = 2000,
        headless: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "url": url,
            "waitUntil": wait_until,
            "settleMs": int(settle_ms),
            "headless": bool(headless),
        }
        if runtime_id is not None:
            body["runtimeId"] = runtime_id
        if proxy_profile is not None:
            body["proxyProfile"] = proxy_profile
        return await self.request_json("POST", "/desktop/browser/recon", json_body=body, timeout=60.0)

    async def inspect_browser_dom(
        self,
        url: str,
        *,
        selector: str | None = None,
        actions: list[dict[str, Any]] | None = None,
        runtime_id: str | None = None,
        proxy_profile: str | None = None,
        headless: bool = True,
        limit: int = 10,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "url": url,
            "actions": list(actions or []),
            "headless": bool(headless),
            "limit": int(limit),
        }
        if selector is not None:
            body["selector"] = selector
        if runtime_id is not None:
            body["runtimeId"] = runtime_id
        if proxy_profile is not None:
            body["proxyProfile"] = proxy_profile
        return await self.request_json("POST", "/desktop/browser/inspect", json_body=body, timeout=60.0)

    async def list_flow_snapshots(self, rule_id: str) -> dict[str, Any]:
        return await self.request_json("GET", f"/desktop/rules/{rule_id}/snapshots")

    async def rollback_flow_snapshot(self, rule_id: str, version: int) -> dict[str, Any]:
        return await self.request_json("POST", f"/desktop/rules/{rule_id}/snapshots/{int(version)}/rollback")

    async def list_tasks(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        q: str = "",
        status: str | None = None,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        return await self.request_json(
            "GET",
            "/desktop/tasks",
            params={
                "page": page,
                "pageSize": page_size,
                "q": q,
                "status": status,
                "ruleId": rule_id,
            },
        )

    async def list_node_manager_packages(self) -> dict[str, Any]:
        return await self.request_json("GET", "/node-manager/packages")
