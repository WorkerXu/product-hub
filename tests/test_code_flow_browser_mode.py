"""Comprehensive tests for Code Flow Managed Browser Mode (Approach C), Live Preview, MCP Recon Tools, and Plugin 0.2.3."""

from __future__ import annotations

import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from csrf_test_helpers import attach_csrf
import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))

from backend.code_flow_runner import CodeFlowRunner, is_high_risk_cookie
from backend.code_flow_schema import normalize_code_flow_workflow
from backend.runtime_providers import (
    DesktopBrowserPool,
    DesktopChromiumProvider,
    _open_local_cdp,
    _protect_browser_storage,
    create_provider_from_profile,
    detect_executable_path,
)
from backend.server import create_desktop_app
from geefox_actuator.browser.proxy import LocalProxyBridge, ProxySpec, needs_local_proxy_bridge_for_cdp
from geefox_actuator.browser.session import sanitize_http_headers
from product_hub_mcp.client import ProductHubClient
from product_hub_mcp.server import create_mcp_server


CHROME_AVAILABLE = bool(detect_executable_path("local-chrome"))
requires_chrome = pytest.mark.skipif(not CHROME_AVAILABLE, reason="Local Google Chrome binary not installed")


class _TestClientTransport(httpx.AsyncBaseTransport):
    def __init__(self, test_client: TestClient) -> None:
        self._tc = test_client

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        headers = dict(request.headers)
        content = await request.aread()

        def _do() -> httpx.Response:
            resp = self._tc.request(
                request.method,
                path,
                headers=headers,
                content=content or None,
            )
            return httpx.Response(
                status_code=resp.status_code,
                headers=list(resp.headers.multi_items()),
                content=resp.content,
                request=request,
            )

        return await asyncio.to_thread(_do)


async def _call_mcp(mcp: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = await mcp.call_tool(name, args or {})
    if hasattr(raw, "structured_content") and isinstance(raw.structured_content, dict):
        return raw.structured_content
    if hasattr(raw, "content") and raw.content:
        return json.loads(raw.content[0].text)
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
        return raw[1]
    content = raw[0] if isinstance(raw, tuple) else raw
    if isinstance(content, list) and content:
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected tool response for {name}: {raw!r}")


@pytest.fixture()
def browser_fixture_server():
    """Local HTTP server serving HTML, interactive DOM, XHR JSON with sensitive headers, and cookies."""
    state: dict[str, Any] = {"apiHits": 0, "imageHits": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path

            if path == "/":
                html = """<!doctype html>
<html>
<head><title>Fixture Shop</title></head>
<body>
  <h1 id="heading">Welcome Shop</h1>
  <input id="search-box" type="text" value="" />
  <select id="cat-select">
    <option value="all">All</option>
    <option value="books">Books</option>
  </select>
  <button id="load-btn" onclick="loadMore()">Load Items</button>
  <button id="go-next" onclick="location.href='/page2'">Next Page</button>
  <img id="hero-img" src="/pixel.png" width="2" height="2" />
  <ul id="items">
    <li class="card"><a class="title" href="/item/1">Alpha Widget</a><span class="price">19.9</span></li>
    <li class="card"><a class="title" href="/item/2">Beta Gadget</a><span class="price">29.5</span></li>
    <li class="card"><a class="title" href="/item/3">Gamma Tool</a><span class="price">39.0</span></li>
  </ul>
  <div id="dynamic-out"></div>
  <script>
    fetch('/api/products?page=1&api_key=RAW_QUERY_SECRET_12345')
      .then(r => r.json())
      .then(d => { document.getElementById('dynamic-out').textContent = 'loaded:' + d.items.length; });
    function loadMore() {
      fetch('/api/products?page=2').then(r => r.json()).then(d => {
        const ul = document.getElementById('items');
        for (const it of d.items) {
          const li = document.createElement('li');
          li.className = 'card';
          li.innerHTML = `<a class="title" href="/item/${it.id}">${it.name}</a><span class="price">${it.price}</span>`;
          ul.appendChild(li);
        }
      });
    }
  </script>
</body>
</html>"""
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Set-Cookie", "session_token=SUPER_SECRET_SESS_987654; Path=/; HttpOnly")
                self.send_header("Set-Cookie", "lang=zh-CN; Path=/")
                self.send_header("Set-Cookie", "theme=light; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/page2":
                body = b"<!doctype html><html><head><title>Page Two</title></head><body><h1 id='p2'>Second Page</h1></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/products":
                state["apiHits"] += 1
                qs = parse_qs(parsed.query)
                page_no = qs.get("page", ["1"])[0]
                payload = {
                    "ok": True,
                    "page": int(page_no),
                    "api_secret": "SHOULD_REDACT_IN_RECON_55555",
                    "items": [
                        {"id": f"p{page_no}_1", "name": f"Item {page_no}.1", "price": 100},
                        {"id": f"p{page_no}_2", "name": f"Item {page_no}.2", "price": 200},
                    ],
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "api_auth=SECRET_API_COOKIE_44444; Path=/")
                self.send_header("Authorization", "Bearer SECRET_HEADER_TOKEN_77777")
                self.send_header("X-Api-Key", "SECRET_X_API_KEY_88888")
                self.send_header("X-Page-Info", f"page-{page_no}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/pixel.png":
                state["imageHits"] += 1
                # 1x1 transparent PNG
                png = base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
                )
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
                return

            if path == "/cookies-echo":
                cookie_hdr = self.headers.get("Cookie", "")
                body = json.dumps({"cookieHeader": cookie_hdr}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()


# =============================================================================
# 1. Schema, Redaction & Proxy Unit Tests (no Chrome required)
# =============================================================================


def test_code_flow_schema_browser_mode_and_cdp_validation():
    base = {"kind": "code_flow", "entryCode": "def run(ctx):\n    return 1\n"}

    # Backward-compatible default: browserMode="none", browserCdpEnabled=False
    norm_default = normalize_code_flow_workflow(base)
    assert norm_default["browserMode"] == "none"
    assert norm_default["browserCdpEnabled"] is False

    # Valid managed mode without CDP
    norm_managed = normalize_code_flow_workflow({**base, "browserMode": "managed"})
    assert norm_managed["browserMode"] == "managed"
    assert norm_managed["browserCdpEnabled"] is False

    # Valid managed mode with CDP
    norm_cdp = normalize_code_flow_workflow({**base, "browserMode": "managed", "browserCdpEnabled": True})
    assert norm_cdp["browserMode"] == "managed"
    assert norm_cdp["browserCdpEnabled"] is True

    # Invalid: browserCdpEnabled=True when browserMode="none"
    with pytest.raises(ValueError, match="browserCdpEnabled"):
        normalize_code_flow_workflow({**base, "browserMode": "none", "browserCdpEnabled": True})


def test_cookie_and_header_redaction_boundaries():
    # High-risk cookies MUST be flagged
    assert is_high_risk_cookie({"name": "session_id", "value": "sess_abc123", "httpOnly": False}) is True
    assert is_high_risk_cookie({"name": "cf_clearance", "value": "cf_12345678", "httpOnly": False}) is True
    assert is_high_risk_cookie({"name": "csrf_token", "value": "csrf_999999", "httpOnly": False}) is True
    assert is_high_risk_cookie({"name": "prefs", "value": "secret_http_only", "httpOnly": True}) is True
    assert is_high_risk_cookie({"name": "opaque", "value": "a1b2c3d4e5f6g7h8i9j0k1", "httpOnly": False}) is True

    # Trivial UI cookies MUST NOT be flagged (never corrupt scraped Data Center text!)
    assert is_high_risk_cookie({"name": "lang", "value": "zh-CN", "httpOnly": False}) is False
    assert is_high_risk_cookie({"name": "theme", "value": "default", "httpOnly": False}) is False
    assert is_high_risk_cookie({"name": "currency", "value": "CNY", "httpOnly": False}) is False

    # Response header sanitizer strips sensitive headers while keeping safe ones
    sanitized = sanitize_http_headers({
        "Content-Type": "application/json",
        "X-Page-Info": "page-1",
        "Authorization": "Bearer secret",
        "Cookie": "sid=123",
        "Set-Cookie": "sid=456; HttpOnly",
        "X-Api-Key": "k123",
        "Proxy-Authorization": "Basic abc",
    })
    assert sanitized == {"content-type": "application/json", "x-page-info": "page-1"}


def test_reject_cdp_on_extension_bridge_and_external_connect(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        attach_csrf(tc)
        wf_cdp = {
            "kind": "code_flow",
            "id": "wf_cdp_invalid",
            "name": "CDP Invalid Test",
            "entryCode": "def run(ctx):\n    return 1\n",
            "browserMode": "managed",
            "browserCdpEnabled": True,
        }
        # Reject upfront on rt_extension_bridge
        r_ext = tc.post("/desktop/rules", json={"workflow": wf_cdp, "runtimeId": "rt_extension_bridge"})
        assert r_ext.status_code == 422
        assert "CDP" in r_ext.text or "逃生舱" in r_ext.text

        # Seed an external CDP runtime (kind="cdp", connectionMode="connect") and verify rejection
        with sqlite3.connect(tmp_path / "data" / "desktop.db") as conn:
            conn.execute(
                """
                INSERT INTO runtime_profiles (
                    id, name, kind, logo_key, tag, is_default, summary, features_json,
                    executable_path, connection_mode, cdp_endpoint, user_data_dir,
                    tab_isolation, headless, proxy_url, fingerprint_config_json,
                    last_probe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "rt_ext_cdp",
                    "外部 CDP 浏览器",
                    "cdp",
                    "chrome",
                    "外部连接",
                    0,
                    "External CDP runtime",
                    "[]",
                    "",
                    "connect",
                    "http://127.0.0.1:9222",
                    "",
                    "isolated",
                    1,
                    "",
                    "{}",
                    "{}",
                    "2026-12-10T00:00:00+00:00",
                ),
            )
            conn.commit()
        r_conn = tc.post("/desktop/rules", json={"workflow": wf_cdp, "runtimeId": "rt_ext_cdp"})
        assert r_conn.status_code == 422
        assert "CDP" in r_conn.text or "逃生舱" in r_conn.text

        r_conn_dry = tc.post(
            "/desktop/code-flows/dry-run",
            json={"workflow": wf_cdp, "runtimeId": "rt_ext_cdp"},
        )
        assert r_conn_dry.status_code == 422

        with pytest.raises(ValueError, match="外部 CDP 连接模式不支持"):
            create_provider_from_profile(
                {"id": "rt_ext_cdp", "kind": "cdp", "connectionMode": "connect", "cdpEndpoint": "http://127.0.0.1:9222"},
                expose_cdp=True,
            )

        # Inline dry-run MUST reject rt_extension_bridge even without CDP
        wf_ext_inline = {
            "kind": "code_flow",
            "name": "Inline Ext",
            "entryCode": "def run(ctx):\n    return 1\n",
            "browserMode": "managed",
            "browserCdpEnabled": False,
        }
        r_inline_ext = tc.post(
            "/desktop/code-flows/dry-run",
            json={"workflow": wf_ext_inline, "runtimeId": "rt_extension_bridge"},
        )
        assert r_inline_ext.status_code == 422
        assert "Product Hub 插件连接" in r_inline_ext.text


@pytest.mark.asyncio
async def test_local_cdp_preserves_cloak_args_and_routes_auth_proxy_via_bridge(tmp_path: Path, monkeypatch):
    """Verify _open_local_cdp preserves CloakBrowser args/ignore_default_args & LocalProxyBridge handles HTTP auth."""
    # 1. Verify LocalProxyBridge supports authenticated HTTP upstream proxy without leaking creds in argv
    upstream_auth_seen: list[str] = []

    class FakeUpstreamProxy(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            upstream_auth_seen.append(self.headers.get("Proxy-Authorization", ""))
            body = b'{"proxied": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    up_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamProxy)
    up_port = up_srv.server_address[1]
    up_thread = threading.Thread(target=up_srv.serve_forever, daemon=True)
    up_thread.start()
    spec = ProxySpec(protocol="http", host="127.0.0.1", port=up_port, username="alice", password="pw_secret_999")
    assert needs_local_proxy_bridge_for_cdp(spec) is True
    bridge = LocalProxyBridge(spec)
    try:
        local_url = await bridge.start()
        assert "127.0.0.1" in local_url
        assert "pw_secret_999" not in local_url
        async with httpx.AsyncClient(proxy=local_url, trust_env=False, timeout=5.0) as cli:
            resp = await cli.get("http://example.invalid/test")
            assert resp.status_code == 200
            assert resp.json() == {"proxied": True}
        expected_auth = "Basic " + base64.b64encode(b"alice:pw_secret_999").decode("ascii")
        assert upstream_auth_seen == [expected_auth]
    finally:
        await bridge.close()
        up_srv.shutdown()
        up_srv.server_close()

    # 2. Verify _open_local_cdp preserves all CloakBrowser args and strips ignore_default_args
    captured_argv: list[str] = []

    class _FakeProc:
        pid = 43210
        returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return 0

    class _FakeCdpSess:
        async def send(self, method: str) -> dict[str, Any]:
            assert method == "SystemInfo.getProcessInfo"
            return {"processInfo": [{"type": "browser", "id": 43210}]}

        async def detach(self) -> None:
            return None

    class _FakeBrowser:
        contexts = [object()]

        async def new_browser_cdp_session(self) -> _FakeCdpSess:
            return _FakeCdpSess()

    class _FakeChromium:
        async def connect_over_cdp(self, endpoint: str, timeout: int = 15000) -> _FakeBrowser:
            assert endpoint.startswith("ws://127.0.0.1:")
            return _FakeBrowser()

    class _FakePlaywright:
        chromium = _FakeChromium()

    fake_bin = tmp_path / "cloak-chrome"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
        captured_argv.extend(str(a) for a in args)
        return _FakeProc()

    async def _fake_wait_ep(port: int, proc: Any) -> str:
        return f"ws://127.0.0.1:{port}/devtools/browser/test-uuid"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr("backend.runtime_providers._wait_for_explicit_debug_endpoint", _fake_wait_ep)

    browser, proc, ep = await _open_local_cdp(
        _FakePlaywright(),  # type: ignore[arg-type]
        tmp_path / "prof",
        {
            "executable_path": str(fake_bin),
            "headless": True,
            "proxy": {"server": "http://127.0.0.1:18888", "bypass": "localhost"},
            "args": [
                "--no-sandbox",
                "--fingerprint=42424",
                "--fingerprint-platform=linux",
                "--lang=en-US",
                "--enable-automation",  # should be stripped via ignore_default_args
            ],
            "ignore_default_args": ["--enable-automation", "--enable-unsafe-swiftshader"],
        },
        explicit_port=True,
    )
    assert ep.endswith("/devtools/browser/test-uuid")
    assert "--no-sandbox" in captured_argv
    assert "--fingerprint=42424" in captured_argv
    assert "--fingerprint-platform=linux" in captured_argv
    assert "--lang=en-US" in captured_argv
    assert "--proxy-server=http://127.0.0.1:18888" in captured_argv
    assert "--proxy-bypass-list=localhost" in captured_argv
    assert "--enable-automation" not in captured_argv
    assert any(a.startswith("--remote-debugging-port=") for a in captured_argv)


def test_preview_endpoints_never_spawn_orphan_sessions_for_managed_ids(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        attach_csrf(tc)
        hub = app.state.hub
        for sid in ("task_nonexistent_123", "dry_nonexistent_456"):
            r_nav = tc.post(
                f"/api/actuator/sessions/{sid}/preview-navigate",
                json={"url": "https://example.com"},
            )
            assert r_nav.status_code == 409
            r_act = tc.post(
                f"/api/actuator/sessions/{sid}/preview-action",
                json={"action": "home"},
            )
            assert r_act.status_code == 409
            assert sid not in hub.sessions


# =============================================================================
# 2. Real Headless Chrome E2E Tests (ctx.browser SDK, CDP, Isolation, Checkpoints)
# =============================================================================


@requires_chrome
def test_managed_browser_ctx_sdk_full_e2e_and_redaction(tmp_path: Path, browser_fixture_server):
    base_url, srv_state = browser_fixture_server
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    entry_code = f"""def run(ctx):
    with ctx.stage("browse", "浏览并提取") as st:
        ctx.browser.block_resources(["image"])
        cap_id = ctx.browser.start_capture("/api/products", json_only=True)
        nav = ctx.browser.goto("{base_url}/")
        assert nav["status"] == 200
        assert ctx.browser.title() == "Fixture Shop"
        assert ctx.browser.wait_for("#dynamic-out", timeout_ms=8000) is True

        # Interaction: fill, select, click -> triggers page=2 API
        ctx.browser.fill("#search-box", "hello")
        assert ctx.browser.eval("() => document.getElementById('search-box').value") == "hello"
        ctx.browser.select("#cat-select", "books")
        assert ctx.browser.eval("() => document.getElementById('cat-select').value") == "books"
        ctx.browser.scroll(200)
        ctx.browser.click("#load-btn")
        ctx.browser.sleep(400)

        # query_all with field specs
        cards = ctx.browser.query_all(
            "li.card",
            fields={{"title": "a.title::text", "href": "a.title::@href", "price": "span.price::text"}},
        )
        assert len(cards) >= 5, f"Expected >=5 cards, got {{len(cards)}}"

        # Read captured responses: headers sanitized, JSON body intact
        captured = ctx.browser.read_captured(cap_id, clear=True)
        ctx.browser.stop_capture(cap_id)
        assert len(captured) >= 2
        for entry in captured:
            hdrs = entry["headers"]
            assert "authorization" not in hdrs
            assert "set-cookie" not in hdrs
            assert "x-api-key" not in hdrs
            assert hdrs.get("x-page-info", "").startswith("page-")
            assert isinstance(entry["body"], dict) and "items" in entry["body"]

        # Cookies & high-risk redaction boundary
        cookies = ctx.browser.cookies()
        by_name = {{c["name"]: c["value"] for c in cookies}}
        assert by_name["lang"] == "zh-CN"
        assert by_name["theme"] == "light"
        assert "SUPER_SECRET_SESS_987654" in by_name["session_token"]

        # Screenshot
        shot = ctx.browser.screenshot(label="shop_page")
        assert shot["bytes"] > 100

        # Tabs & navigation
        tab = ctx.browser.new_tab("{base_url}/page2")
        assert tab["index"] == 1
        assert ctx.browser.title() == "Page Two"
        ctx.browser.switch_tab(0)
        assert ctx.browser.title() == "Fixture Shop"
        ctx.browser.switch_tab(1)
        ctx.browser.close_tab()
        assert ctx.browser.title() == "Fixture Shop"

        # wait_for_human auto-skips in headless/MCP dry-run
        human_res = ctx.browser.wait_for_human("登录检查", "请登录")
        assert human_res["skipped"] is True
        assert human_res["reason"] == "dry_run_auto_skip"

        # rotate_identity raises clear error on non-CloakBrowser
        rot_err = ""
        try:
            ctx.browser.rotate_identity()
        except Exception as exc:
            rot_err = str(exc)
        assert "CloakBrowser" in rot_err

        # Emit both UI cookie values (must survive!) and high-risk cookie value (must be redacted!)
        ctx.emit(
            "shop_items",
            [
                {{
                    "record_key": "k1",
                    "title": cards[0]["title"],
                    "lang": by_name["lang"],
                    "theme": by_name["theme"],
                    "leaked_session": by_name["session_token"],
                }}
            ],
            business_key="record_key",
        )
        ctx.log("leaked=" + by_name["session_token"] + " ok=" + by_name["lang"])
    return {{"cards": len(cards), "shotPath": shot["path"], "captured": len(captured)}}
"""

    with TestClient(app) as tc:
        attach_csrf(tc)
        wf = {
            "kind": "code_flow",
            "id": "wf_browser_e2e",
            "name": "Browser E2E Flow",
            "entryCode": entry_code,
            "browserMode": "managed",
            "browserCdpEnabled": False,
        }
        save_r = tc.post("/desktop/rules", json={"workflow": wf, "runtimeId": "rt_local_chrome"})
        assert save_r.status_code == 200, save_r.text
        saved_rule = save_r.json()
        assert saved_rule["runtimeId"] == "rt_local_chrome"
        assert saved_rule["workflow"]["browserMode"] == "managed"

        dry_r = tc.post("/desktop/rules/wf_browser_e2e/dry-run", json={"inputs": {}, "headless": True})
        assert dry_r.status_code == 200, dry_r.text
        res = dry_r.json()
        assert res["status"] == "completed", res
        assert res["result"]["cards"] >= 5
        assert res["result"]["captured"] >= 2

        # Image resource was blocked!
        assert srv_state["imageHits"] == 0

        # Ephemeral dry-run screenshot artifact cleaned up!
        assert not Path(res["result"]["shotPath"]).exists()

        # High-risk cookie redacted, trivial UI cookies preserved!
        emitted = res["datasets"]["shop_items"][0]
        assert emitted["lang"] == "zh-CN"
        assert emitted["theme"] == "light"
        assert emitted["leaked_session"] == "***"
        assert "SUPER_SECRET_SESS_987654" not in json.dumps(res)

        # Hub has zero leftover sessions!
        assert len(app.state.hub.sessions) == 0


@requires_chrome
def test_cdp_escape_hatch_sync_async_redaction_and_non_destructive_disconnect(tmp_path: Path, browser_fixture_server):
    base_url, _ = browser_fixture_server
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    sync_code = f"""def run(ctx):
    ctx.browser.goto("{base_url}/")
    ws_url = ctx.browser.cdp_endpoint()
    assert ws_url.startswith("ws://127.0.0.1:")
    ctx.log("cdp=" + ws_url)
    with ctx.browser.playwright() as (browser, context, page):
        assert page.title() == "Fixture Shop"
        page.goto("{base_url}/page2")
        assert page.title() == "Page Two"
        # Same context cookies visible
        cnames = {{c["name"] for c in context.cookies()}}
        assert "lang" in cnames
    # After exiting context manager, host browser MUST still be alive on Page Two!
    assert ctx.browser.title() == "Page Two"
    ctx.emit("cdp_test", [{{"record_key": "r1", "leak": ws_url, "title": ctx.browser.title()}}], business_key="record_key")
    return {{"title": ctx.browser.title(), "wsUrlLeak": ws_url}}
"""

    async_code = f"""async def run(ctx):
    ctx.browser.goto("{base_url}/")
    # Sync playwright() inside async def MUST raise a clear hint
    hint_err = ""
    try:
        with ctx.browser.playwright():
            pass
    except RuntimeError as exc:
        hint_err = str(exc)
    assert "async_playwright" in hint_err
    async with ctx.browser.async_playwright() as (browser, context, page):
        t = await page.title()
        assert t == "Fixture Shop"
        await page.goto("{base_url}/page2")
    assert ctx.browser.title() == "Page Two"
    return {{"title": ctx.browser.title()}}
"""

    disabled_code = """def run(ctx):
    ctx.browser.cdp_endpoint()
"""

    with TestClient(app) as tc:
        attach_csrf(tc)
        # 1. Sync CDP escape hatch
        r1 = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "Sync CDP",
                    "entryCode": sync_code,
                    "browserMode": "managed",
                    "browserCdpEnabled": True,
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
            },
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["status"] == "completed", d1
        assert d1["result"]["title"] == "Page Two"
        # CDP URL MUST be completely redacted everywhere!
        serialized = json.dumps(d1)
        assert "/devtools/browser/" not in serialized
        assert "ws://127.0.0.1:" not in serialized
        assert d1["datasets"]["cdp_test"][0]["leak"] == "***"
        assert len(app.state.hub.sessions) == 0

        # 2. Async CDP escape hatch
        r2 = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "Async CDP",
                    "entryCode": async_code,
                    "browserMode": "managed",
                    "browserCdpEnabled": True,
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
            },
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["status"] == "completed", d2
        assert d2["result"]["title"] == "Page Two"

        # 3. Calling cdp_endpoint when browserCdpEnabled=False fails with PermissionError
        r3 = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "CDP Disabled",
                    "entryCode": disabled_code,
                    "browserMode": "managed",
                    "browserCdpEnabled": False,
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
            },
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["status"] == "failed"
        assert "browserCdpEnabled=false" in (d3.get("error") or "")


@requires_chrome
def test_dry_run_storage_snapshot_readonly_and_inline_clean_isolation(tmp_path: Path, browser_fixture_server):
    base_url, _ = browser_fixture_server
    parsed = urlsplit(base_url)
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    with TestClient(app) as tc:
        attach_csrf(tc)
        store = app.state.desktop_store
        chrome_rt = store.get_runtime("rt_local_chrome")
        prof_dir = Path(chrome_rt["userDataDir"]).expanduser().resolve()
        prof_dir.mkdir(parents=True, exist_ok=True)
        seed_storage = {
            "cookies": [
                {
                    "name": "saved_login",
                    "value": "SEED_COOKIE_11111",
                    "domain": parsed.hostname,
                    "path": "/",
                    "expires": -1,
                    "httpOnly": False,
                    "secure": False,
                    "sameSite": "Lax",
                }
            ],
            "origins": [],
        }
        storage_file = prof_dir / "geefox-storage.dat"
        original_bytes = _protect_browser_storage(json.dumps(seed_storage).encode("utf-8"), encrypt=True)
        storage_file.write_bytes(original_bytes)

        check_code = f"""def run(ctx):
    ctx.browser.goto("{base_url}/cookies-echo")
    before = ctx.browser.text("body")
    ctx.browser.set_cookies([{{
        "name": "mutated_cookie",
        "value": "SHOULD_NOT_PERSIST",
        "url": "{base_url}/",
    }}])
    return {{"before": before}}
"""
        # 1. Saved-rule dry-run SEES saved storage snapshot, but NEVER writes back!
        save_r = tc.post(
            "/desktop/rules",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "id": "wf_snap_test",
                    "name": "Snap Test",
                    "entryCode": check_code,
                    "browserMode": "managed",
                },
                "runtimeId": "rt_local_chrome",
            },
        )
        assert save_r.status_code == 200
        saved_dry = tc.post("/desktop/rules/wf_snap_test/dry-run", json={"headless": True})
        assert saved_dry.status_code == 200
        sd = saved_dry.json()
        assert sd["status"] == "completed", sd
        assert "saved_login=SEED_COOKIE_11111" in sd["result"]["before"]
        # Disk storage file untouched!
        assert storage_file.read_bytes() == original_bytes

        # 2. Unsaved inline dry-run uses CLEAN ephemeral profile (cannot read saved cookies!)
        inline_dry = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "Inline Clean",
                    "entryCode": check_code,
                    "browserMode": "managed",
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
            },
        )
        assert inline_dry.status_code == 200
        id_res = inline_dry.json()
        assert id_res["status"] == "completed", id_res
        assert "SEED_COOKIE_11111" not in id_res["result"]["before"]


@requires_chrome
def test_interactive_dry_run_wait_for_human_preview_ws_and_takeover(tmp_path: Path, browser_fixture_server):
    base_url, _ = browser_fixture_server
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    preview_sid = "dry_interactive_test01"

    code = f"""def run(ctx):
    ctx.browser.goto("{base_url}/")
    cp = ctx.browser.wait_for_human(
        "请完成人工验证",
        "点击页面按钮后继续",
        input_fields=[{{"key": "otp", "label": "验证码", "required": True}}],
        timeout_seconds=30,
    )
    return {{"cp": cp, "url": ctx.browser.url()}}
"""
    with TestClient(app) as tc:
        attach_csrf(tc)
        save_r = tc.post(
            "/desktop/rules",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "id": "wf_human_dry",
                    "name": "Human Dry Run",
                    "entryCode": code,
                    "browserMode": "managed",
                },
                "runtimeId": "rt_local_chrome",
            },
        )
        assert save_r.status_code == 200

        dry_holder: dict[str, Any] = {}

        def _run_dry() -> None:
            resp = tc.post(
                "/desktop/rules/wf_human_dry/dry-run",
                json={
                    "headless": True,
                    "previewSessionId": preview_sid,
                    "autoSkipHuman": False,
                },
            )
            dry_holder["status_code"] = resp.status_code
            dry_holder["body"] = resp.json()

        # Connect preview WS and trigger interactive dry-run concurrently
        seen_events: list[dict[str, Any]] = []
        with tc.websocket_connect(f"/ws/actuator/preview/{preview_sid}") as ws:
            ready_msg = ws.receive_json()
            assert ready_msg["type"] == "ready"

            t = threading.Thread(target=_run_dry, daemon=True)
            t.start()

            cp_id: str | None = None
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and cp_id is None:
                msg = ws.receive()
                if "bytes" in msg and msg["bytes"] is not None:
                    ws.send_text("frame.ack")
                elif "text" in msg and msg["text"]:
                    parsed = json.loads(msg["text"])
                    seen_events.append(parsed)
                    if parsed.get("type") == "checkpoint.waiting":
                        cp_id = parsed["checkpoint"]["checkpointId"]

            assert cp_id is not None, f"Never received checkpoint.waiting; events={seen_events}"

            # While awaiting_human=True, preview-navigate MUST be allowed!
            nav_r = tc.post(
                f"/api/actuator/sessions/{preview_sid}/preview-navigate",
                json={"url": f"{base_url}/page2"},
            )
            assert nav_r.status_code == 200, nav_r.text

            # Resolve checkpoint with user inputs
            res_r = tc.post(
                f"/api/actuator/human-checkpoints/{cp_id}/resolve",
                json={"action": "resume", "userInputs": {"otp": "654321"}},
            )
            assert res_r.status_code == 200

            # Wait for checkpoint.resolved & session.ended
            got_resolved = False
            got_ended = False
            deadline2 = time.monotonic() + 15.0
            while time.monotonic() < deadline2 and not (got_resolved and got_ended):
                msg = ws.receive()
                if "bytes" in msg and msg["bytes"] is not None:
                    ws.send_text("frame.ack")
                elif "text" in msg and msg["text"]:
                    parsed = json.loads(msg["text"])
                    if parsed.get("type") == "checkpoint.resolved":
                        got_resolved = True
                    elif parsed.get("type") == "session.ended":
                        got_ended = True

            t.join(timeout=15.0)
            assert got_resolved is True
            assert got_ended is True

        assert dry_holder["status_code"] == 200
        body = dry_holder["body"]
        assert body["status"] == "completed", body
        assert body["result"]["cp"]["skipped"] is False
        assert body["result"]["cp"]["userInputs"] == {"otp": "654321"}
        assert body["result"]["url"].endswith("/page2")
        assert preview_sid not in app.state.hub.sessions


@requires_chrome
def test_zero_zombie_teardown_on_script_error_and_timeout(tmp_path: Path, browser_fixture_server):
    base_url, _ = browser_fixture_server
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    eph_root = tmp_path / "data" / "ephemeral-profiles"

    err_code = f"""def run(ctx):
    ctx.browser.goto("{base_url}/")
    raise RuntimeError("boom_after_browser_open")
"""
    timeout_code = f"""def run(ctx):
    ctx.browser.goto("{base_url}/")
    ctx.browser.sleep(30000)
"""
    with TestClient(app) as tc:
        attach_csrf(tc)
        r_err = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "Error Cleanup",
                    "entryCode": err_code,
                    "browserMode": "managed",
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
            },
        )
        assert r_err.status_code == 200
        assert r_err.json()["status"] == "failed"
        assert "boom_after_browser_open" in (r_err.json().get("error") or "")
        assert len(app.state.hub.sessions) == 0

        r_to = tc.post(
            "/desktop/code-flows/dry-run",
            json={
                "workflow": {
                    "kind": "code_flow",
                    "name": "Timeout Cleanup",
                    "entryCode": timeout_code,
                    "browserMode": "managed",
                },
                "runtimeId": "rt_local_chrome",
                "headless": True,
                "timeoutSeconds": 4,
            },
        )
        assert r_to.status_code == 200
        assert r_to.json()["status"] == "failed"
        assert "超时" in (r_to.json().get("error") or "")
        assert len(app.state.hub.sessions) == 0
        # All ephemeral profile directories cleaned up cleanly!
        if eph_root.exists():
            assert list(eph_root.iterdir()) == []


@requires_chrome
@pytest.mark.asyncio
async def test_mcp_40_tools_browser_recon_inspect_and_managed_code_flow(tmp_path: Path, browser_fixture_server):
    base_url, _ = browser_fixture_server
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")

    with TestClient(app) as tc:
        attach_csrf(tc)
        client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
        mcp = create_mcp_server(client=client, export_dir=tmp_path / "data" / "exports")

        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert len(names) == 40
        assert "recon_browser_page" in names
        assert "inspect_browser_dom" in names

        # 1. recon_browser_page (read-only, sanitized)
        recon = await _call_mcp(
            mcp,
            "recon_browser_page",
            {
                "url": f"{base_url}/?token=TOP_SECRET_URL_TOKEN_12345",
                "runtimeId": "rt_local_chrome",
                "settleMs": 600,
                "headless": True,
            },
        )
        assert recon["ok"] is True
        assert recon["title"] == "Fixture Shop"
        assert recon["cookiesCount"] >= 3
        assert "TOP_SECRET_URL_TOKEN_12345" not in json.dumps(recon)
        assert "SUPER_SECRET_SESS_987654" not in json.dumps(recon)
        assert "RAW_QUERY_SECRET_12345" not in json.dumps(recon)
        assert "SHOULD_REDACT_IN_RECON_55555" not in json.dumps(recon)
        assert len(recon["apiCandidates"]) >= 1
        assert len(app.state.hub.sessions) == 0

        # 2. inspect_browser_dom (with click action + selector probe)
        insp = await _call_mcp(
            mcp,
            "inspect_browser_dom",
            {
                "url": f"{base_url}/",
                "selector": "li.card",
                "actions": [{"actionType": "click", "selector": "#load-btn"}, {"actionType": "waitFor", "waitMs": 300}],
                "runtimeId": "rt_local_chrome",
                "headless": True,
                "limit": 10,
            },
        )
        assert insp["ok"] is True
        assert insp["matchedCount"] >= 5
        assert len(insp["matchedSamples"]) >= 5
        assert insp["actionResults"][0]["ok"] is True
        assert len(app.state.hub.sessions) == 0

        # 3. create_code_flow / update_code_flow (partial update preserves browserMode & runtimeId) / dry_run_code_flow
        created = await _call_mcp(
            mcp,
            "create_code_flow",
            {
                "name": "MCP Managed Browser Flow",
                "entryCode": f'def run(ctx):\n    ctx.browser.goto("{base_url}/")\n    return {{"t": ctx.browser.title()}}\n',
                "browserMode": "managed",
                "runtimeId": "rt_local_chrome",
                "browserCdpEnabled": False,
            },
        )
        assert created["ok"] is True
        assert created["requiresBrowser"] is True
        assert created["runtimeId"] == "rt_local_chrome"
        rule_id = created["rule"]["id"]

        # Partial update omitting browserMode/runtimeId MUST preserve them!
        updated = await _call_mcp(
            mcp,
            "update_code_flow",
            {"ruleId": rule_id, "description": "Updated description only"},
        )
        assert updated["ok"] is True
        assert updated["browserMode"] == "managed"
        assert updated["runtimeId"] == "rt_local_chrome"

        dry = await _call_mcp(mcp, "dry_run_code_flow", {"ruleId": rule_id, "headless": True})
        assert dry["ok"] is True
        assert dry["result"]["t"] == "Fixture Shop"


def test_plugin_manifests_versions_in_sync():
    manifest_paths = [
        REPO_ROOT / "plugins/claude/.claude-plugin/plugin.json",
        REPO_ROOT / "plugins/codex/.codex-plugin/plugin.json",
        REPO_ROOT / ".claude-plugin/marketplace.json",
        REPO_ROOT / ".agents/plugins/marketplace.json",
    ]
    versions = {}
    for path in manifest_paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        versions[str(path)] = data["plugins"][0]["version"] if "plugins" in data else data["version"]
    assert len(set(versions.values())) == 1, versions
    major, minor, patch = (int(x) for x in next(iter(versions.values())).split("."))
    assert (major, minor, patch) >= (0, 2, 3), versions

    shared_skill = (REPO_ROOT / "plugins/shared/skills/product-hub-dataflow/SKILL.md").read_text(encoding="utf-8")
    assert "40 tools" in shared_skill
    assert "recon_browser_page" in shared_skill
    assert "inspect_browser_dom" in shared_skill
    assert "ctx.browser" in shared_skill
    assert (REPO_ROOT / "plugins/claude/skills/product-hub-dataflow/SKILL.md").read_text(encoding="utf-8") == shared_skill
    assert (REPO_ROOT / "plugins/codex/skills/product-hub-dataflow/SKILL.md").read_text(encoding="utf-8") == shared_skill
