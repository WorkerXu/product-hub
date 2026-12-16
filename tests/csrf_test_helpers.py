"""Shared test-side helper for acquiring real CSRF tokens on TestClient sessions."""

from __future__ import annotations

from fastapi.testclient import TestClient


def csrf_headers(client: TestClient) -> dict[str, str]:
    """Fetch a genuine CSRF cookie from `/desktop/csrf-token` and return headers without mutating client defaults."""
    resp = client.get("/desktop/csrf-token")
    assert resp.status_code == 200, resp.text
    token = resp.json()["csrfToken"]
    assert token
    return {
        "X-Product-Hub-CSRF": token,
        "X-Requested-With": "fetch",
    }


def attach_csrf(client: TestClient) -> TestClient:
    """Fetch a genuine CSRF cookie from `/desktop/csrf-token` and bind the header on `client`."""
    client.headers.update(csrf_headers(client))
    return client
