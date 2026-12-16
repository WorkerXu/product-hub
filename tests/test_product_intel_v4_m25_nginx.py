"""T2 integration. Real TCP peer, Basic Auth, nginx auth_request and WebSocket upgrade."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import Request, WebSocket
from fastapi.testclient import TestClient
from websockets.sync.client import connect
from websockets.exceptions import InvalidStatus

from backend.server import create_desktop_app
from test_product_intel_v4_m25_review import setup, batch, ROOT, API, ok


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def nginx_config(root, port, up, secret):
    def proxy(location, **kw):
        user = "$remote_user" if location == "/" else ""
        internal = location == "= /_internal/auth/ws-cookie"
        ws = location == "/ws/"
        trusted = internal or ws or location == "/"
        config = kw.get("config", "")
        headers = {
            "X-Product-Hub-Proxy-Secret": secret if trusted else "",
            "X-Product-Hub-Remote-User": user,
            "X-Product-Hub-Auth-Enabled": "1" if internal else "",
            "Host": "$http_host",
            "X-Forwarded-Host": "$http_host",
            "X-Forwarded-Proto": "$scheme",
            "X-Forwarded-For": "$http_cf_connecting_ip",
            "X-Real-IP": "$remote_addr",
            "X-Original-Host": "$http_host" if internal else "",
            "X-Original-Origin": "$http_origin" if internal else "",
            "Forwarded": "",
            "Authorization": "$http_authorization" if location == "/mcp" else "",
        }
        if ws:
            headers.update(Upgrade="$http_upgrade", Connection="upgrade")
        if internal:
            headers["Content-Length"] = ""
        lines = "\n".join(f'proxy_set_header {h} "{v}";' for h, v in headers.items())
        return f"location {location} {{ {config} {lines} proxy_http_version 1.1; proxy_pass http://127.0.0.1:{up}; }}"

    return f"""worker_processes 1;
    pid {root}/nginx.pid;
    error_log {root}/error.log;
    events {{ worker_connections 64; }}
    http {{
      access_log off;
      client_body_temp_path {root}/body;
      proxy_temp_path {root}/proxy;
      fastcgi_temp_path {root}/fastcgi;
      scgi_temp_path {root}/scgi;
      uwsgi_temp_path {root}/uwsgi;
      server {{ listen 127.0.0.1:{port};
        {proxy("/", config=f'auth_basic "Test"; auth_basic_user_file {root}/users;')}
        {proxy("= /_internal/auth/ws-cookie", config="internal; proxy_pass_request_body off;")}
        {proxy("/ws/", config="auth_request /_internal/auth/ws-cookie;")}
        {proxy("/mcp")}
        {proxy("= /favicon.ico")}
      }}
    }}"""


def test_auth_modes(tmp_path):
    for mode, secret, host in (
        ("local_unauthenticated", None, "0.0.0.0"),
        ("proxy_authenticated", "short", "127.0.0.1"),
        ("proxy_authenticated", "", "127.0.0.1"),
        ("typo", None, "localhost"),
    ):
        with pytest.raises(ValueError):
            create_desktop_app(tmp_path, auth_mode=mode, proxy_secret=secret, listen_host=host)


@pytest.mark.parametrize(
    "secret",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("a" * 32, id="32-hex"),
        pytest.param("a" * 33, id="33-hex"),
        pytest.param("a" * 62, id="31-bytes"),
        pytest.param("a" * 63, id="63-hex"),
        pytest.param("a" * 65, id="odd-above-minimum"),
        pytest.param("a" * 63 + "g", id="64-non-hex"),
        pytest.param("a" * 64 + "  ", id="whitespace"),
    ],
)
def test_invalid_proxy_secret_rejects_startup(tmp_path, monkeypatch, secret):
    monkeypatch.setenv("PRODUCT_HUB_AUTH_MODE", "proxy_authenticated")
    if secret is None:
        monkeypatch.delenv("PRODUCT_HUB_PROXY_SECRET", raising=False)
    else:
        monkeypatch.setenv("PRODUCT_HUB_PROXY_SECRET", secret)
    with pytest.raises(ValueError, match="PRODUCT_HUB_PROXY_SECRET"):
        create_desktop_app(tmp_path)


@pytest.mark.parametrize("byte_count", [32, 64], ids=["64-hex", "128-hex"])
def test_valid_proxy_secret_accepts_startup(tmp_path, monkeypatch, byte_count):
    secret = secrets.token_hex(byte_count).upper()
    monkeypatch.setenv("PRODUCT_HUB_AUTH_MODE", "proxy_authenticated")
    monkeypatch.setenv("PRODUCT_HUB_PROXY_SECRET", secret)
    with TestClient(create_desktop_app(tmp_path)) as client:
        headers = {"X-Product-Hub-Proxy-Secret": secret, "X-Product-Hub-Auth-Enabled": "0"}
        assert client.get("/_internal/auth/ws-cookie", headers=headers).status_code == 204


def test_nginx_auth_chain(tmp_path, monkeypatch):
    nginx = Path("/usr/sbin/nginx")
    assert nginx.is_file()
    for name, val in (
        ("REVIEWERS", "alice,bob,bot"),
        ("RELEASERS", "alice"),
        ("AI_OPERATORS", "bot"),
        ("REVIEW_VIEWERS", ""),
    ):
        monkeypatch.setenv("PRODUCT_HUB_" + name, val)
    store, pid, *_ = setup(tmp_path)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "favicon.ico").write_bytes(b"icon")
    secret = secrets.token_hex(32)
    app = create_desktop_app(store.data_dir, dist, auth_mode="proxy_authenticated", proxy_secret=secret)

    @app.get("/_test/peer")
    def peer(request: Request):
        return [request.client.host, request.headers.get("x-forwarded-for")]

    @app.websocket("/ws/m25")
    async def handshake(ws: WebSocket):
        await ws.accept()
        await ws.send_text("ok")
        await ws.close()

    up, port = free_port(), free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=up,
            proxy_headers=False,
            forwarded_allow_ips="",
            log_level="error",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    digest = base64.b64encode(hashlib.sha1(b"fiction").digest()).decode()
    (tmp_path / "users").write_text("".join(f"{name}:{{SHA}}{digest}\n" for name in ("alice", "bob", "bot", "viewer")))
    cfg = tmp_path / "nginx.conf"
    cfg.write_text(nginx_config(tmp_path, port, up, secret))
    thread.start()
    proc = subprocess.Popen([str(nginx), "-c", str(cfg), "-p", str(tmp_path), "-g", "daemon off;"])
    url = f"http://127.0.0.1:{port}"
    backend = f"http://127.0.0.1:{up}"
    spoof = {
        "X-Product-Hub-Remote-User": "alice",
        "X-Product-Hub-Proxy-Secret": "bad",
        "X-Product-Hub-Auth-Enabled": "0",
        "CF-Connecting-IP": "203.0.113.10",
        "X-Forwarded-For": "203.0.113.10",
    }

    def browser(name):
        c = httpx.Client(base_url=url, auth=(name, "fiction"), trust_env=False, headers=spoof)
        token = ok(c.get("/api/actuator" + ROOT + "/csrf-token"))["csrfToken"]
        c.headers.update({"X-Product-Hub-CSRF": token, "Origin": url, "Sec-Fetch-Site": "same-origin"})
        return c

    clients = []
    try:
        for _ in range(500):
            if server.started and proc.poll() is None:
                break
            time.sleep(0.01)
        assert server.started and proc.poll() is None
        assert httpx.get(url + ROOT + "/csrf-token", headers=spoof).status_code == 401
        for path in (ROOT + "/csrf-token", "/_internal/auth/ws-cookie"):
            for headers in (spoof, {}):
                r = httpx.get(backend + path, headers=headers)
                assert r.status_code == 401 and "set-cookie" not in r.headers
        assert httpx.get(url + "/favicon.ico", headers=spoof).content == b"icon"
        with httpx.stream("GET", url + "/mcp", headers=spoof) as response:
            assert response.status_code == 200
        clients.extend(browser(name) for name in ("alice", "bob", "bot", "viewer"))
        alice, bob, bot, viewer = clients
        assert ok(alice.get("/_test/peer")) == ["127.0.0.1", "203.0.113.10"]
        assert ok(bob.get(API + "/status", params={"profileId": pid}))["operator"]["currentOperator"] == "bob"
        assert app.state.ws_cookie_auth.verify_token(alice.cookies["ph_ws_session"])[0] == "alice"
        wsurl = url.replace("http:", "ws:") + "/ws/m25"
        with connect(
            wsurl,
            origin=url,
            additional_headers={"Cookie": "ph_ws_session=" + alice.cookies["ph_ws_session"]},
            proxy=None,
        ) as ws:
            assert ws.recv() == "ok"
        with pytest.raises(InvalidStatus):
            connect(wsurl, origin=url, additional_headers={"Cookie": "ph_ws_session=fake"}, proxy=None)
        for token in ("fake", app.state.ws_cookie_auth.issue_token("alice", now=1), bob.cookies["ph_ws_session"]):
            r = alice.get(ROOT + "/csrf-token", headers={"Cookie": "ph_ws_session=" + token})
            assert r.status_code == 401 and "set-cookie" not in r.headers
        payload = dict(**batch(pid), action="approve")
        path = API + "/decisions"
        for override in (
            {"Origin": "null"},
            {"Origin": "https://foreign.invalid"},
            {"Sec-Fetch-Site": "cross-site"},
            {"X-Product-Hub-CSRF": ""},
            {"X-Product-Hub-CSRF": "fake"},
        ):
            ok(alice.post(path, json=payload, headers=override), 403)
        for t, code in (
            (bob.cookies["ph_csrf_token"], "csrf_subject_mismatch"),
            ("fake", "csrf_token_invalid"),
            (app.state.review_auth.issue(hashlib.sha256(b"proxy:alice").hexdigest()[:32], 0), "csrf_token_invalid"),
        ):
            result = alice.post(path, json=payload, headers={"Cookie": "ph_csrf_token=" + t, "X-Product-Hub-CSRF": t})
            assert ok(result, 403)["detail"]["code"] == code
        # Refresh an expired CSRF credential without replaying a write.
        expired = app.state.review_auth.issue(hashlib.sha256(b"proxy:alice").hexdigest()[:32], 0)
        fresh = ok(alice.get(ROOT + "/csrf-token", headers={"Cookie": "ph_csrf_token=" + expired}))["csrfToken"]
        assert fresh != expired and fresh == alice.cookies["ph_csrf_token"]
        alice.headers["X-Product-Hub-CSRF"] = fresh
        assert ok(alice.post(path, json=payload, headers={"Cookie": ""}), 403)["detail"]["code"] == "csrf_token_invalid"
        monkeypatch.setenv("PRODUCT_HUB_REVIEW_VIEWERS", "bob")
        ok(viewer.get(API + "/status", params={"profileId": pid}), 403)
        monkeypatch.setenv("PRODUCT_HUB_REVIEW_VIEWERS", "")
        ok(viewer.post(path, json=payload), 403)
        ok(bob.post(API + "/releases", json={}), 403)
        monkeypatch.setenv("PRODUCT_HUB_RELEASERS", "")
        ok(alice.post(API + "/releases", json={}), 403)
        monkeypatch.setenv("PRODUCT_HUB_REVIEWERS", "")
        ok(alice.post(path, json=payload), 403)
        monkeypatch.setenv("PRODUCT_HUB_REVIEWERS", "alice,bot")
        for i in (1, 2, 3):
            r = bot.post(path, json=dict(**batch(pid, ids=[f"c{i}"]), action="approve"))
            assert ok(r, 403)["detail"]["code"] == "ai_approval_restricted_section"
        ok(bot.post(path, json=payload))
        assert store.get_review_candidate("c0")["spotCheckStatus"] == "pending_spot_check"
        check = batch(pid, version=2, key="check")
        assert ok(bot.post(API + "/spot-check", json=check), 403)["detail"]["code"] == "ai_spot_check_forbidden"
        ok(alice.post(API + "/spot-check", json=check))
        assert (
            ok(alice.post(path, json=dict(**batch(pid, ids=["c1"], key="human"), action="approve")))["operator"]
            == "alice"
        )
        with store._connect() as db:
            db.execute("UPDATE pi_profiles SET maintenance_job_id='failed' WHERE id=?", (pid,))
        ok(alice.post(path, json=payload), 503)
    finally:
        for c in clients:
            c.close()
        proc.terminate()
        proc.wait(timeout=5)
        server.should_exit = True
        thread.join(timeout=10)
        store.close()


def test_nginx_global_csrf_and_mcp_chain(tmp_path):
    """Real nginx -> uvicorn(proxy_headers=False): global non-PI CSRF + anonymous `/mcp` tools + review isolation."""
    nginx = Path("/usr/sbin/nginx")
    assert nginx.is_file()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "favicon.ico").write_bytes(b"icon")
    secret = secrets.token_hex(32)
    app = create_desktop_app(tmp_path / "data", dist, auth_mode="proxy_authenticated", proxy_secret=secret)

    up, port = free_port(), free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=up,
            proxy_headers=False,
            forwarded_allow_ips="",
            log_level="error",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    digest = base64.b64encode(hashlib.sha1(b"fiction").digest()).decode()
    (tmp_path / "users").write_text("".join(f"{name}:{{SHA}}{digest}\n" for name in ("alice", "bob")))
    cfg = tmp_path / "nginx.conf"
    cfg.write_text(nginx_config(tmp_path, port, up, secret))
    thread.start()
    proc = subprocess.Popen([str(nginx), "-c", str(cfg), "-p", str(tmp_path), "-g", "daemon off;"])
    url = f"http://127.0.0.1:{port}"
    backend = f"http://127.0.0.1:{up}"
    spoof = {
        "X-Product-Hub-Remote-User": "alice",
        "X-Product-Hub-Proxy-Secret": "bad",
        "X-Ph-Internal-Mcp": "1",
        "_ph_internal_mcp_token": "1",
        "CF-Connecting-IP": "203.0.113.20",
    }

    def browser(name):
        c = httpx.Client(base_url=url, auth=(name, "fiction"), trust_env=False, headers=spoof)
        tok = ok(c.get("/api/actuator/desktop/csrf-token"))["csrfToken"]
        c.headers.update({"X-Product-Hub-CSRF": tok, "Origin": url, "Sec-Fetch-Site": "same-origin"})
        return c

    def _sample_wf(rid: str) -> dict:
        return {
            "kind": "code_flow",
            "version": "1.0",
            "id": rid,
            "name": f"Nginx Flow {rid}",
            "description": "nginx csrf test",
            "browserMode": "none",
            "inputs": [],
            "entryCode": "def run(ctx):\n    return {'ok': True}\n",
        }

    clients = []
    try:
        for _ in range(500):
            if server.started and proc.poll() is None:
                break
            time.sleep(0.01)
        assert server.started and proc.poll() is None

        # 1. External unauthenticated/spoofed requests cannot bypass `/desktop/*` or `/sessions`
        for target_base in (url, backend):
            for path, body in (
                ("/api/actuator/desktop/rules", {"workflow": _sample_wf("wf_anon"), "runtimeId": "rt_none"}),
                ("/api/actuator/desktop/tasks/stop-all", None),
                ("/api/actuator/sessions", {"headless": True}),
            ):
                r = httpx.post(target_base + path, json=body, headers=spoof, trust_env=False)
                assert r.status_code == 401, (target_base, path, r.status_code, r.text)

        alice, bob = browser("alice"), browser("bob")
        clients.extend([alice, bob])

        # 2. Authenticated non-PI writes still enforce strict identity-bound CSRF
        non_pi_writes = [
            ("/api/actuator/desktop/rules", {"workflow": _sample_wf("wf_blocked"), "runtimeId": "rt_none"}),
            ("/api/actuator/desktop/tasks/stop-all", None),
            ("/api/actuator/sessions", {"headless": True}),
        ]
        for path, body in non_pi_writes:
            for override, expected in (
                ({"Cookie": "", "X-Product-Hub-CSRF": ""}, "csrf_token_invalid"),
                ({"Origin": "https://evil.invalid"}, "csrf_origin_mismatch"),
                ({"Origin": "null"}, "csrf_origin_mismatch"),
                ({"Sec-Fetch-Site": "cross-site"}, "csrf_cross_site_blocked"),
                (
                    {"Cookie": "ph_csrf_token=" + bob.cookies["ph_csrf_token"], "X-Product-Hub-CSRF": bob.cookies["ph_csrf_token"]},
                    "csrf_subject_mismatch",
                ),
            ):
                res = alice.post(path, json=body, headers=override)
                assert ok(res, 403)["detail"]["code"] == expected, (path, override, res.text)
        assert not [r for r in app.state.desktop_store.list_rules() if r["id"] == "wf_blocked"]

        # 3. Authenticated Alice with her valid `/desktop/csrf-token` succeeds across all three modules
        created = ok(
            alice.post(
                "/api/actuator/desktop/rules",
                json={"workflow": _sample_wf("wf_alice_nginx"), "runtimeId": "rt_none"},
            )
        )
        assert created["id"] == "wf_alice_nginx"
        stop_res = ok(alice.post("/api/actuator/desktop/tasks/stop-all"))
        assert isinstance(stop_res, dict)
        sess = ok(alice.post("/api/actuator/sessions", json={"headless": True}))
        assert "sessionId" in sess
        assert alice.delete(f"/api/actuator/sessions/{sess['sessionId']}").status_code in (200, 204)

        # 4. Anonymous `/mcp` Streamable HTTP through nginx works end-to-end in proxy_authenticated mode
        mcp_headers = {
            **spoof,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_resp = httpx.post(
            url + "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "nginx-test", "version": "1.0"},
                },
            },
            trust_env=False,
        )
        assert init_resp.status_code == 200, init_resp.text

        list_resp = httpx.post(
            url + "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_workflows", "arguments": {}},
            },
            trust_env=False,
        )
        assert list_resp.status_code == 200, list_resp.text
        list_payload = list_resp.json()["result"]
        assert not list_payload.get("isError"), list_payload
        listed_data = list_payload.get("structuredContent") or json.loads(list_payload["content"][0]["text"])
        assert any(r["id"] == "wf_alice_nginx" for r in listed_data["rules"])

        create_resp = httpx.post(
            url + "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "create_code_flow",
                    "arguments": {
                        "name": "MCP Nginx Created Flow",
                        "entryCode": "def run(ctx):\n    ctx.emit('mcp_nginx', {'ok': True})\n",
                        "browserMode": "none",
                    },
                },
            },
            trust_env=False,
        )
        assert create_resp.status_code == 200, create_resp.text
        create_payload = create_resp.json()["result"]
        assert not create_payload.get("isError"), create_payload
        created_mcp = create_payload.get("structuredContent") or json.loads(create_payload["content"][0]["text"])
        mcp_rule_id = created_mcp["rule"]["id"]
        assert any(r["id"] == mcp_rule_id for r in app.state.desktop_store.list_rules())

        del_resp = httpx.post(
            url + "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "delete_workflow", "arguments": {"ruleId": mcp_rule_id}},
            },
            trust_env=False,
        )
        assert del_resp.status_code == 200, del_resp.text
        assert not del_resp.json()["result"].get("isError")

        # 5. In-process MCP client still cannot touch `/desktop/product-intel/review/*`
        from product_hub_mcp.client import ProductHubApiError

        async def _assert_review_blocked():
            with pytest.raises(ProductHubApiError) as exc:
                await app.state.internal_mcp_client.request_json(
                    "POST", "/desktop/product-intel/review/decisions", json_body={}
                )
            assert exc.value.status_code == 403
            assert "mcp_review_forbidden" in exc.value.detail

        asyncio.run(_assert_review_blocked())
    finally:
        for c in clients:
            c.close()
        proc.terminate()
        proc.wait(timeout=5)
        server.should_exit = True
        thread.join(timeout=10)
