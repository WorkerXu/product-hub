"""Async HTTP client talking to the standalone Product Hub Web backend."""

from __future__ import annotations

import os
from typing import Any

import httpx


DEFAULT_BACKEND_URL = "http://127.0.0.1:8765"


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
    ) -> None:
        self._explicit_base_url = base_url.rstrip("/") if base_url else None
        self.timeout = timeout
        self._transport = transport

    @property
    def base_url(self) -> str:
        if self._explicit_base_url:
            return self._explicit_base_url
        return os.environ.get("PRODUCT_HUB_URL", DEFAULT_BACKEND_URL).rstrip("/")

    def _make_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": timeout if timeout is not None else self.timeout,
            "trust_env": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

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
        async with self._make_client(timeout=timeout) as client:
            try:
                resp = await client.request(
                    method,
                    path,
                    params=clean_params or None,
                    json=json_body,
                )
            except httpx.ConnectError as exc:
                raise RuntimeError(
                    f"Cannot connect to Product Hub backend at {self.base_url}. "
                    "Start it first with scripts/start-web.sh or set PRODUCT_HUB_URL."
                ) from exc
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
        async with self._make_client(timeout=timeout) as client:
            try:
                resp = await client.request(method, path, json=json_body)
            except httpx.ConnectError as exc:
                raise RuntimeError(
                    f"Cannot connect to Product Hub backend at {self.base_url}. "
                    "Start it first with scripts/start-web.sh or set PRODUCT_HUB_URL."
                ) from exc
        if not resp.is_success:
            detail = ""
            try:
                payload = resp.json()
                detail = str(payload.get("detail") or resp.text[:500])
            except Exception:
                detail = resp.text[:500]
            raise ProductHubApiError(resp.status_code, detail or resp.reason_phrase, str(resp.url))
        return resp.content, dict(resp.headers)
