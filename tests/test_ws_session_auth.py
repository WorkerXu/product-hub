"""Unit tests for signed WebSocket session cookie issuance and nginx auth_request validation."""

from __future__ import annotations

from pathlib import Path
import secrets
import time

from fastapi.testclient import TestClient

from backend.server import create_desktop_app
from backend.ws_session_auth import (
    COOKIE_NAME,
    WsSessionCookieManager,
    is_same_origin,
    parse_cookie_value,
)


def test_ws_session_cookie_manager_issue_verify_and_refresh(tmp_path: Path) -> None:
    mgr = WsSessionCookieManager(tmp_path, ttl_seconds=3600, renew_threshold_seconds=1800)
    secret_file = tmp_path / ".ws_session_secret"
    assert secret_file.is_file()
    assert (secret_file.stat().st_mode & 0o777) == 0o600

    now = 1_800_000_000.0
    token = mgr.issue_token("admin", now=now)
    assert mgr.verify_token(token, now=now + 10) == ("admin", int(now) + 3600)
    # Tampered signature rejected
    assert mgr.verify_token(token[:-1] + ("A" if token[-1] != "A" else "B"), now=now + 10) is None
    # Expired token rejected
    assert mgr.verify_token(token, now=now + 3601) is None

    # Fresh token does not need refresh; near-expiry or different user does
    cookie_hdr = f"other=1; {COOKIE_NAME}={token}"
    assert mgr.needs_cookie_refresh(cookie_hdr, "admin", now=now + 100) is False
    assert mgr.needs_cookie_refresh(cookie_hdr, "admin", now=now + 2000) is True
    assert mgr.needs_cookie_refresh(cookie_hdr, "bob", now=now + 100) is True
    assert mgr.needs_cookie_refresh("", "admin", now=now + 100) is True

    # Reloaded manager reads the same secret file
    mgr2 = WsSessionCookieManager(tmp_path, ttl_seconds=3600)
    assert mgr2.verify_token(token, now=now + 10) == ("admin", int(now) + 3600)


def test_is_same_origin_blocks_cswsh() -> None:
    assert is_same_origin(None, "product-hub.xtmzb127896.space") is True
    assert is_same_origin("https://product-hub.xtmzb127896.space", "product-hub.xtmzb127896.space") is True
    assert is_same_origin("https://product-hub.xtmzb127896.space", "product-hub.xtmzb127896.space:443") is True
    assert is_same_origin("http://127.0.0.1:8765", "127.0.0.1:8765") is True

    assert is_same_origin("https://evil.example", "product-hub.xtmzb127896.space") is False
    assert is_same_origin("https://product-hub.xtmzb127896.space.evil.com", "product-hub.xtmzb127896.space") is False
    assert is_same_origin("null", "product-hub.xtmzb127896.space") is False
    assert is_same_origin("http://127.0.0.1:9999", "127.0.0.1:8765") is False


def test_server_issues_ws_cookie_and_validates_auth_request_endpoint(tmp_path: Path) -> None:
    secret = secrets.token_hex(32)
    app = create_desktop_app(data_dir=tmp_path, auth_mode="proxy_authenticated", proxy_secret=secret)
    with TestClient(app, headers={"X-Product-Hub-Proxy-Secret": secret}) as client:
        # 1. Request without trusted remote-user header never sets cookie
        r_anon = client.get("/api/actuator/health")
        assert r_anon.status_code == 200
        assert COOKIE_NAME not in (r_anon.headers.get("set-cookie") or "")

        # 2. When Basic Auth is disabled, /_internal/auth/ws-cookie returns 204
        r_disabled = client.get(
            "/_internal/auth/ws-cookie",
            headers={"X-Product-Hub-Auth-Enabled": "0"},
        )
        assert r_disabled.status_code == 204

        # 3. When Basic Auth is enabled, missing cookie returns 401
        r_missing = client.get(
            "/_internal/auth/ws-cookie",
            headers={
                "X-Product-Hub-Auth-Enabled": "1",
                "X-Original-Host": "product-hub.xtmzb127896.space",
                "X-Original-Origin": "https://product-hub.xtmzb127896.space",
            },
        )
        assert r_missing.status_code == 401

        # 4. Request authenticated by nginx Basic Auth sets HttpOnly Secure cookie
        r_authed = client.get(
            "/api/actuator/health",
            headers={
                "X-Product-Hub-Remote-User": "admin",
                "X-Forwarded-Proto": "https",
            },
        )
        assert r_authed.status_code == 200
        set_cookie = r_authed.headers.get("set-cookie") or ""
        assert f"{COOKIE_NAME}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Lax" in set_cookie
        assert "Secure" in set_cookie
        token = parse_cookie_value(set_cookie.split(";", 1)[0])
        assert token

        # 5. Subsequent request with valid cookie does not spam Set-Cookie
        r_repeat = client.get(
            "/api/actuator/health",
            headers={
                "X-Product-Hub-Remote-User": "admin",
                "X-Forwarded-Proto": "https",
                "Cookie": f"{COOKIE_NAME}={token}",
            },
        )
        assert r_repeat.status_code == 200
        assert COOKIE_NAME not in (r_repeat.headers.get("set-cookie") or "")

        # 6. /_internal/auth/ws-cookie accepts valid cookie + matching Origin
        r_ok = client.get(
            "/_internal/auth/ws-cookie",
            headers={
                "X-Product-Hub-Auth-Enabled": "1",
                "X-Original-Host": "product-hub.xtmzb127896.space",
                "X-Original-Origin": "https://product-hub.xtmzb127896.space",
                "Cookie": f"{COOKIE_NAME}={token}",
            },
        )
        assert r_ok.status_code == 204

        # 7. Cross-site Origin is rejected even with valid cookie
        r_cswsh = client.get(
            "/_internal/auth/ws-cookie",
            headers={
                "X-Product-Hub-Auth-Enabled": "1",
                "X-Original-Host": "product-hub.xtmzb127896.space",
                "X-Original-Origin": "https://evil.example",
                "Cookie": f"{COOKIE_NAME}={token}",
            },
        )
        assert r_cswsh.status_code == 401
