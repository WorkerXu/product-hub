"""Comprehensive tests for native Dynamic Proxy Pool support (Plan B)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sqlite3
import threading
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi.testclient import TestClient
from csrf_test_helpers import attach_csrf
import httpx
import pytest

from backend import server as backend_server
from backend.code_flow_runner import CodeFlowRunner
from backend.db_adapter import DatabaseAdapter
from backend.dynamic_proxy_pool import (
    DynamicProxyPoolManager,
    GenericHttpApiProvider,
    KdlDpsProvider,
    compute_kdl_signature,
    sanitize_proxy_error,
)
from backend.store import DesktopStore
from geefox_actuator.browser.proxy import ProxyResolverContext, ProxySpec

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeClock:
    def __init__(self, mono: float = 1000.0, wall: float = 1_760_000_000.0) -> None:
        self.mono = mono
        self.wall = wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


def _start_local_http_proxy_server(
    *,
    tag: str,
    status_override: int | None = None,
    recorded_requests: list[str] | None = None,
) -> tuple[ThreadingHTTPServer, int]:
    """Minimal local HTTP forward proxy returning JSON identifying which proxy handled the request."""

    class _ProxyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if recorded_requests is not None:
                recorded_requests.append(f"{tag}:{self.path}")
            if status_override is not None:
                self.send_response(status_override)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"proxy": tag, "status": status_override}).encode("utf-8"))
                return
            payload = json.dumps({"proxy": tag, "url": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def _find_unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_kdl_hmac_sha1_signature_matches_protocol() -> None:
    params = {
        "num": 5,
        "secret_id": "demo_kdl_sid_001",
        "format": "json",
        "pt": 2,
        "sign_type": "hmacsha1",
        "timestamp": 1760000123,
    }
    secret_key = "demo_kdl_skey_secret_999"

    expected_query = urlencode(sorted((k, str(v)) for k, v in params.items()))
    expected_sign_str = f"GET/api/getdps?{expected_query}"
    expected_sig = base64.b64encode(
        hmac.new(secret_key.encode("utf-8"), expected_sign_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    actual_sig = compute_kdl_signature("GET", "/api/getdps", params, secret_key)
    assert actual_sig == expected_sig


@pytest.mark.asyncio
async def test_kdl_dps_provider_signing_parsing_and_error_redaction() -> None:
    captured_urls: list[str] = []
    secret_id = "demo_sid_alpha_77"
    secret_key = "demo_skey_super_secret_88"
    proxy_pass = "demo_proxy_pwd_42"

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        parsed = urlsplit(str(request.url))
        assert parsed.path == "/api/getdps"
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        assert qs["format"] == "json"
        assert qs["sign_type"] == "hmacsha1"
        assert qs["secret_id"] == secret_id
        assert qs["num"] == "3"
        assert qs["pt"] == "2"

        provided_sig = qs.pop("signature")
        expected_sig = compute_kdl_signature("GET", "/api/getdps", qs, secret_key)
        assert provided_sig == expected_sig

        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "success",
                "data": {
                    "count": 2,
                    "proxy_list": ["198.51.100.10:30001", "198.51.100.11:30002"],
                    "order_left_count": 85,
                },
            },
        )

    profile = {
        "id": "px_kdl_1",
        "name": "KDL Test Pool",
        "sourceType": "dynamic_pool",
        "providerKind": "kdl_dps",
        "protocol": "socks5",
        "username": "demo_user_1",
        "password": proxy_pass,
        "bypass": "localhost",
        "poolConfig": {
            "baseUrl": "https://dps.kdlapi.com",
            "poolSize": 3,
            "ttlSeconds": 1680,
            "refreshBufferSeconds": 30,
            "rotationPolicy": "sticky_session",
            "quotaWarnThreshold": 100,
            "kdlPt": 2,
        },
        "providerSecrets": {"secretId": secret_id, "secretKey": secret_key},
    }

    provider = KdlDpsProvider()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        res = await provider.fetch(profile, count=3, client=client, now_wall=lambda: 1_760_000_500.0)

    assert len(captured_urls) == 1
    assert res.order_left_count == 85
    assert len(res.specs) == 2
    assert res.specs[0].protocol == "socks5"
    assert res.specs[0].host == "198.51.100.10"
    assert res.specs[0].port == 30001
    assert res.specs[0].username == "demo_user_1"
    assert res.specs[0].password == proxy_pass
    assert res.specs[0].bypass == "localhost"

    # Verify pt=1 maps cleanly to HTTP protocol
    profile_http = {**profile, "protocol": "http", "poolConfig": {**profile["poolConfig"], "kdlPt": 1}}

    def _http_pt_handler(request: httpx.Request) -> httpx.Response:
        qs = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        assert qs["pt"] == "1"
        return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"proxy_list": ["198.51.100.12:8080"], "order_left_count": 500}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_pt_handler)) as client:
        res_http = await provider.fetch(profile_http, count=1, client=client)
    assert res_http.specs[0].protocol == "http"
    assert res_http.specs[0].port == 8080

    # Verify error sanitization never leaks raw secret values
    redacted = sanitize_proxy_error(
        f"upstream failed for {secret_id} / {secret_key} / {proxy_pass}",
        profile,
    )
    assert secret_id not in redacted
    assert secret_key not in redacted
    assert proxy_pass not in redacted


@pytest.mark.asyncio
async def test_generic_http_api_provider_json_and_text_lines() -> None:
    provider = GenericHttpApiProvider()
    captured_headers: dict[str, str] = {}
    captured_methods: list[str] = []

    def _json_handler(request: httpx.Request) -> httpx.Response:
        captured_methods.append(request.method)
        for k, v in request.headers.items():
            captured_headers[k.lower()] = v
        assert "num=2" in str(request.url)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "nodes": [
                        "203.0.113.10:8080",
                        {"ip": "203.0.113.11", "port": 1080, "protocol": "socks5"},
                    ],
                    "quota": {"remaining": 42},
                },
            },
        )

    json_profile = {
        "id": "px_gen_json",
        "name": "Generic JSON Pool",
        "sourceType": "dynamic_pool",
        "providerKind": "generic_http_api",
        "protocol": "http",
        "username": "gen_user",
        "password": "gen_password_999",
        "bypass": "",
        "poolConfig": {
            "fetchUrl": "https://api.proxy.example/list?num={num}",
            "method": "GET",
            "headers": {"X-Custom": "demo-val"},
            "responseFormat": "json",
            "listJsonPath": "result.nodes",
            "quotaJsonPath": "result.quota.remaining",
            "defaultProtocol": "http",
        },
        "providerSecrets": {
            "apiToken": "demo_bearer_token_xyz",
            "authHeader": "X-Api-Key: demo_header_secret_abc",
        },
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(_json_handler)) as client:
        res = await provider.fetch(json_profile, count=2, client=client)

    assert captured_methods == ["GET"]
    assert captured_headers["x-custom"] == "demo-val"
    assert captured_headers["x-api-key"] == "demo_header_secret_abc"
    assert captured_headers["authorization"] == "Bearer demo_bearer_token_xyz"
    assert res.order_left_count == 42
    assert len(res.specs) == 2
    assert res.specs[0].as_url() == "http://gen_user:gen_password_999@203.0.113.10:8080"
    assert res.specs[1].as_url() == "socks5://gen_user:gen_password_999@203.0.113.11:1080"

    # Now test text_lines + POST
    def _text_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(
            200,
            text="# comment line\n\n203.0.113.20:9001\nsocks5://u2:p2@203.0.113.21:9002\n",
        )

    text_profile = {
        "id": "px_gen_text",
        "name": "Generic Text Pool",
        "sourceType": "dynamic_pool",
        "providerKind": "generic_http_api",
        "protocol": "socks5",
        "username": "fallback_u",
        "password": "fallback_p",
        "bypass": "",
        "poolConfig": {
            "fetchUrl": "https://api.proxy.example/text",
            "method": "POST",
            "headers": {},
            "responseFormat": "text_lines",
            "listJsonPath": "",
            "quotaJsonPath": "",
            "defaultProtocol": "socks5",
        },
        "providerSecrets": {},
    }

    async with httpx.AsyncClient(transport=httpx.MockTransport(_text_handler)) as client:
        text_res = await provider.fetch(text_profile, count=2, client=client)

    assert text_res.order_left_count is None
    assert len(text_res.specs) == 2
    assert text_res.specs[0].as_url() == "socks5://fallback_u:fallback_p@203.0.113.20:9001"
    assert text_res.specs[1].as_url() == "socks5://u2:p2@203.0.113.21:9002"


@pytest.mark.asyncio
async def test_single_flight_refill_ttl_expiry_eviction_and_rotation_policies() -> None:
    clock = _FakeClock()
    fetch_calls: list[int] = []
    batch_counter = {"n": 0}

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.03)
        qs = parse_qs(urlsplit(str(request.url)).query)
        num = int(qs.get("num", ["1"])[0])
        fetch_calls.append(num)
        batch_counter["n"] += 1
        b = batch_counter["n"]
        ips = [f"198.51.100.{b * 10 + i}:{30000 + i}" for i in range(1, num + 1)]
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {"proxy_list": ips, "order_left_count": max(0, 120 - b * 25)},
            },
        )

    mgr = DynamicProxyPoolManager(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_async_handler)),
        monotonic_fn=lambda: clock.mono,
        wall_clock_fn=lambda: clock.wall,
    )

    profile = {
        "id": "px_pool_1",
        "name": "Concurrent Pool",
        "sourceType": "dynamic_pool",
        "providerKind": "kdl_dps",
        "protocol": "socks5",
        "username": "u_pool",
        "password": "p_pool_secret",
        "bypass": "",
        "poolConfig": {
            "baseUrl": "https://dps.kdlapi.com",
            "poolSize": 4,
            "ttlSeconds": 120,
            "refreshBufferSeconds": 30,  # Effective TTL = 90s
            "rotationPolicy": "sticky_session",
            "quotaWarnThreshold": 100,
            "kdlPt": 2,
        },
        "providerSecrets": {"secretId": "demo_sid_1", "secretKey": "demo_skey_1"},
    }

    # 1. On-demand refill: 12 concurrent acquires across 4 distinct sticky sessions fetch
    #    1 IP per distinct session (4 total, zero idle over-fetch) and reuse sticky bindings.
    specs = await asyncio.gather(
        *[mgr.acquire(profile, session_key=f"sess_{i % 4}") for i in range(12)]
    )
    assert fetch_calls == [1, 1, 1, 1]
    assert len(specs) == 12
    assert len({f"{s.host}:{s.port}" for s in specs}) == 4

    # 2. Sticky session returns identical endpoint for same session_key without refetch
    s0_a = await mgr.acquire(profile, session_key="sess_0")
    s0_b = await mgr.acquire(profile, session_key="sess_0")
    assert f"{s0_a.host}:{s0_a.port}" == f"{s0_b.host}:{s0_b.port}"
    assert len(fetch_calls) == 4

    # 3. Force-rotate evicts sess_0's old IP and fetches strictly 1 replacement
    s0_rotated = await mgr.acquire(profile, session_key="sess_0", force_rotate=True)
    assert f"{s0_rotated.host}:{s0_rotated.port}" != f"{s0_a.host}:{s0_a.port}"
    assert fetch_calls[-1] == 1
    st_after_rot = mgr.get_pool_status("px_pool_1", pool_config=profile["poolConfig"])
    assert st_after_rot["evictedCount"] == 1
    assert st_after_rot["orderLeftCount"] == 0
    assert st_after_rot["lowQuotaWarning"] is True

    # 4. Active failure eviction via full URL drops the lease immediately
    evicted = mgr.report_failure("px_pool_1", s0_rotated.as_url(), reason="proxy timeout")
    assert evicted is True
    st_after_fail = mgr.get_pool_status("px_pool_1", pool_config=profile["poolConfig"])
    assert st_after_fail["evictedCount"] == 2
    assert all(l["endpoint"] != f"{s0_rotated.host}:{s0_rotated.port}" for l in st_after_fail["leases"])

    # 5. TTL expiration (advance beyond 90s effective TTL) automatically prunes entries
    clock.advance(95.0)
    st_expired = mgr.get_pool_status("px_pool_1", pool_config=profile["poolConfig"])
    assert st_expired["activeCount"] == 0
    assert st_expired["leases"] == []

    # Next acquire refills fresh batch
    prev_fetches = len(fetch_calls)
    fresh = await mgr.acquire(profile, session_key="sess_0")
    assert len(fetch_calls) == prev_fetches + 1
    assert fresh.host.startswith("198.51.100.")

    # 6. per_request rotation rotates across all live entries without pinning
    per_req_profile = {
        **profile,
        "id": "px_pool_rr",
        "poolConfig": {**profile["poolConfig"], "poolSize": 3, "rotationPolicy": "per_request"},
    }
    rr_eps = [
        f"{s.host}:{s.port}"
        for s in [await mgr.acquire(per_req_profile, session_key="same_key") for _ in range(3)]
    ]
    assert len(set(rr_eps)) == 3


@pytest.mark.asyncio
async def test_on_demand_quota_saving_no_cross_session_eviction_and_release_reuse() -> None:
    """Verify sticky_session fetches 1 IP at a time, never evicts another active session on new force_rotate, and reuses released leases."""
    clock = _FakeClock()
    fetch_calls: list[int] = []
    seq = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(urlsplit(str(request.url)).query)
        num = int(qs.get("num", ["1"])[0])
        fetch_calls.append(num)
        ips = []
        for _ in range(num):
            seq["n"] += 1
            ips.append(f"198.51.100.{seq['n']}:{35000 + seq['n']}")
        return httpx.Response(
            200,
            json={"code": 0, "msg": "ok", "data": {"proxy_list": ips, "order_left_count": 500 - seq["n"]}},
        )

    mgr = DynamicProxyPoolManager(
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
        monotonic_fn=lambda: clock.mono,
        wall_clock_fn=lambda: clock.wall,
    )
    profile = {
        "id": "px_ondemand",
        "name": "On-Demand Pool",
        "sourceType": "dynamic_pool",
        "providerKind": "kdl_dps",
        "protocol": "socks5",
        "username": "u",
        "password": "p",
        "bypass": "",
        "poolConfig": {
            "baseUrl": "https://dps.kdlapi.com",
            "poolSize": 5,
            "ttlSeconds": 1800,
            "refreshBufferSeconds": 60,
            "rotationPolicy": "sticky_session",
            "quotaWarnThreshold": 100,
            "kdlPt": 2,
        },
        "providerSecrets": {"secretId": "sid", "secretKey": "skey"},
    }

    # 1. Single task on poolSize=5 fetches strictly 1 IP (zero idle waste)
    s1 = await mgr.acquire(profile, session_key="browser:run_1", force_rotate=True)
    assert fetch_calls == [1]
    assert mgr.get_pool_status("px_ondemand", pool_config=profile["poolConfig"])["activeCount"] == 1

    # 2. Second brand-new task with force_rotate=True does NOT evict run_1's lease; fetches 1 distinct IP
    s2 = await mgr.acquire(profile, session_key="browser:run_2", force_rotate=True)
    assert fetch_calls == [1, 1]
    assert f"{s2.host}:{s2.port}" != f"{s1.host}:{s1.port}"
    st2 = mgr.get_pool_status("px_ondemand", pool_config=profile["poolConfig"])
    assert st2["activeCount"] == 2
    assert st2["evictedCount"] == 0

    # 3. Release run_1 on completion -> its healthy lease stays in pool and is reused by run_3 with 0 fetches
    released = mgr.release_sessions_by_prefixes(("browser:run_1", "http:run_1:"))
    assert released == 1
    s3 = await mgr.acquire(profile, session_key="browser:run_3", force_rotate=True)
    assert fetch_calls == [1, 1]
    assert f"{s3.host}:{s3.port}" == f"{s1.host}:{s1.port}"

    # 4. Five concurrent active tasks occupy all 5 slots with strictly 5 total IPs fetched
    s4 = await mgr.acquire(profile, session_key="browser:run_4", force_rotate=True)
    s5 = await mgr.acquire(profile, session_key="browser:run_5", force_rotate=True)
    s6 = await mgr.acquire(profile, session_key="browser:run_6", force_rotate=True)
    assert fetch_calls == [1, 1, 1, 1, 1]
    assert len({f"{s.host}:{s.port}" for s in (s2, s3, s4, s5, s6)}) == 5

    # 5. Mid-run rotation on run_3 evicts ONLY run_3's IP and fetches strictly 1 replacement
    s3_new = await mgr.acquire(profile, session_key="browser:run_3", force_rotate=True)
    assert fetch_calls == [1, 1, 1, 1, 1, 1]
    assert f"{s3_new.host}:{s3_new.port}" != f"{s3.host}:{s3.port}"
    st_final = mgr.get_pool_status("px_ondemand", pool_config=profile["poolConfig"])
    assert st_final["evictedCount"] == 1
    assert st_final["activeCount"] == 5


def test_encrypted_secret_persistence_preservation_and_schema_migration(tmp_path: Path) -> None:
    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "desktop.db"

    # 1. Seed a legacy SQLite DB with old proxy_profiles schema (no source_type / provider_kind / pool_config_json / encrypted_provider_secrets_json)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE proxy_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                protocol TEXT NOT NULL,
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                password TEXT NOT NULL DEFAULT '',
                bypass TEXT NOT NULL,
                group_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                is_default INTEGER NOT NULL DEFAULT 0,
                last_test_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO proxy_profiles
            (id, name, protocol, host, port, username, password, bypass, group_name, enabled, is_default, last_test_json, created_at, updated_at)
            VALUES ('px_legacy_1', 'Legacy Static', 'http', '127.0.0.1', 7890, '', '', '', 'g1', 1, 0, '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
        conn.commit()

    store = DesktopStore(data_dir=data_dir)

    # Legacy static row migrated cleanly with defaults
    legacy = store.get_proxy("px_legacy_1")
    assert legacy["sourceType"] == "static"
    assert legacy["providerKind"] == ""
    assert legacy["poolConfig"] == {}
    assert legacy["host"] == "127.0.0.1"
    assert legacy["port"] == 7890

    # Static validation still rejects empty host/port
    with pytest.raises(ValueError):
        store.create_proxy(name="Bad Static", source_type="static", host="", port=0)

    # Create dynamic_pool profile with empty host/port & encrypted secrets
    secret_id_plain = "demo_sid_9988776655"
    secret_key_plain = "demo_skey_1122334455"
    created = store.create_proxy(
        name="KDL Encrypted Pool",
        source_type="dynamic_pool",
        provider_kind="kdl_dps",
        username="kdl_user",
        password="kdl_proxy_password_123",
        pool_config={"poolSize": 6, "ttlSeconds": 1200, "rotationPolicy": "per_task"},
        provider_secrets={"secretId": secret_id_plain, "secretKey": secret_key_plain},
    )
    assert created["sourceType"] == "dynamic_pool"
    assert created["providerKind"] == "kdl_dps"
    assert created["protocol"] == "socks5"
    assert created["host"] == ""
    assert created["port"] == 0
    assert created["poolConfig"]["kdlPt"] == 2
    assert created["poolConfig"]["poolSize"] == 6
    assert "providerSecrets" not in created
    assert created["password"] == ""
    assert set(created["configuredSecretFields"]) == {"secretId", "secretKey"}
    assert secret_id_plain not in json.dumps(created)
    assert secret_key_plain not in json.dumps(created)

    # Confirm ciphertext at rest in SQLite
    with sqlite3.connect(str(db_path)) as conn:
        raw_enc = conn.execute(
            "SELECT encrypted_provider_secrets_json FROM proxy_profiles WHERE id = ?",
            (created["id"],),
        ).fetchone()[0]
    assert "enc:fernet:" in raw_enc
    assert secret_id_plain not in raw_enc
    assert secret_key_plain not in raw_enc

    # Update unrelated fields with empty/masked providerSecrets -> secrets MUST be preserved
    updated = store.update_proxy(
        created["id"],
        name="KDL Renamed Pool",
        pool_config={"poolSize": 10},
        provider_secrets={"secretId": "", "secretKey": "••••55"},
    )
    assert updated["name"] == "KDL Renamed Pool"
    assert updated["poolConfig"]["poolSize"] == 10
    assert updated["poolConfig"]["ttlSeconds"] == 1200  # preserved!
    resolved = store.get_proxy(created["id"], include_secrets=True)
    assert resolved["providerSecrets"]["secretId"] == secret_id_plain
    assert resolved["providerSecrets"]["secretKey"] == secret_key_plain
    assert resolved["password"] == "kdl_proxy_password_123"

    # Explicit clear of one secret leaves the other intact
    store.update_proxy(created["id"], clear_provider_secrets=["secretId"])
    resolved2 = store.get_proxy(created["id"], include_secrets=True)
    assert "secretId" not in resolved2["providerSecrets"]
    assert resolved2["providerSecrets"]["secretKey"] == secret_key_plain

    # Verify DatabaseAdapter.add_column_safe produces dialect-safe DDL for MySQL and PostgreSQL
    for engine_name, expected_type in (("mysql", "LONGTEXT"), ("postgresql", "TEXT")):
        adapter = DatabaseAdapter(
            tmp_path,
            {
                "engine": engine_name,
                "host": "127.0.0.1",
                "port": 3306 if engine_name == "mysql" else 5432,
                "database": "product_hub",
                "username": "root",
            },
        )
        assert adapter.long_text == expected_type
        executed_sql: list[str] = []

        class _FakeConn:
            def execute(self, sql: str, params: Any = ()) -> Any:
                executed_sql.append(sql)
                return None

        cols = {"id", "name"}
        added = adapter.add_column_safe(
            _FakeConn(),  # type: ignore[arg-type]
            "proxy_profiles",
            "pool_config_json",
            adapter.long_text,
            existing_columns=cols,
            backfill_value="{}",
        )
        assert added is True
        assert f"ALTER TABLE proxy_profiles ADD COLUMN pool_config_json {expected_type}" in executed_sql[0]
        assert "DEFAULT" not in executed_sql[0]
        assert "UPDATE proxy_profiles SET pool_config_json = ? WHERE pool_config_json IS NULL" in executed_sql[1]
        # Idempotent second call executes nothing
        executed_sql.clear()
        assert adapter.add_column_safe(
            _FakeConn(),  # type: ignore[arg-type]
            "proxy_profiles",
            "pool_config_json",
            adapter.long_text,
            existing_columns=cols,
        ) is False
        assert executed_sql == []


def test_desktop_api_dynamic_proxy_crud_test_and_pool_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch_state = {"calls": 0, "order_left": 65}

    def _mock_kdl_transport(request: httpx.Request) -> httpx.Response:
        fetch_state["calls"] += 1
        qs = parse_qs(urlsplit(str(request.url)).query)
        num = int(qs.get("num", ["1"])[0])
        ips = [f"198.51.100.{20 + i}:4000{i}" for i in range(1, num + 1)]
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {"proxy_list": ips, "order_left_count": fetch_state["order_left"]},
            },
        )

    async def _fake_test_egress(spec: ProxySpec, *, timeout_s: float = 8.0) -> dict[str, Any]:
        del timeout_s
        if spec.host == "198.51.100.99":
            return {"ok": False, "error": "connect failed", "checkedAt": "2026-12-10T00:00:00Z"}
        return {
            "ok": True,
            "ipv4": spec.host,
            "ipv6": None,
            "ipv4LatencyMs": 42,
            "ipv6LatencyMs": None,
            "latencyMs": 42,
            "countryCode": "CN",
            "region": "Zhejiang",
            "city": "Hangzhou",
            "timezone": "Asia/Shanghai",
            "checkedAt": "2026-12-10T00:00:00Z",
            "error": None,
        }

    monkeypatch.setattr(backend_server, "test_proxy_egress", _fake_test_egress)

    app = backend_server.create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    app.state.dynamic_proxy_pool._http_client_factory = lambda: httpx.AsyncClient(  # noqa: SLF001
        transport=httpx.MockTransport(_mock_kdl_transport)
    )

    with TestClient(app) as client:
        attach_csrf(client)
        # 1. Create dynamic pool proxy
        create_resp = client.post(
            "/desktop/proxies",
            json={
                "name": "快代理测试池",
                "sourceType": "dynamic_pool",
                "providerKind": "kdl_dps",
                "protocol": "socks5",
                "username": "kdl_u1",
                "password": "kdl_p1_secret",
                "poolConfig": {
                    "poolSize": 3,
                    "ttlSeconds": 1680,
                    "refreshBufferSeconds": 30,
                    "rotationPolicy": "sticky_session",
                    "quotaWarnThreshold": 100,
                },
                "providerSecrets": {
                    "secretId": "demo_api_sid_123456",
                    "secretKey": "demo_api_skey_abcdef",
                },
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        created = create_resp.json()["proxy"]
        pid = created["id"]
        assert created["sourceType"] == "dynamic_pool"
        assert created["poolStatus"]["activeCount"] == 0
        assert created["poolStatus"]["poolSize"] == 3
        assert "demo_api_sid_123456" not in create_resp.text
        assert "demo_api_skey_abcdef" not in create_resp.text
        assert "kdl_p1_secret" not in create_resp.text

        # 2. Refresh pool via POST /desktop/proxies/{id}/pool/refresh
        ref_resp = client.post(f"/desktop/proxies/{pid}/pool/refresh")
        assert ref_resp.status_code == 200, ref_resp.text
        ref_data = ref_resp.json()
        assert ref_data["poolStatus"]["activeCount"] == 3
        assert ref_data["poolStatus"]["orderLeftCount"] == 65
        assert ref_data["poolStatus"]["lowQuotaWarning"] is True
        assert len(ref_data["poolStatus"]["leases"]) == 3

        # 3. GET /desktop/proxies and /desktop/bootstrap both carry live poolStatus
        list_resp = client.get("/desktop/proxies")
        assert list_resp.status_code == 200
        listed = next(p for p in list_resp.json()["proxies"] if p["id"] == pid)
        assert listed["poolStatus"]["activeCount"] == 3
        assert listed["poolStatus"]["orderLeftCount"] == 65
        assert "providerSecrets" not in listed

        boot_resp = client.get("/desktop/bootstrap")
        assert boot_resp.status_code == 200
        boot_px = next(p for p in boot_resp.json()["proxies"] if p["id"] == pid)
        assert boot_px["poolStatus"]["activeCount"] == 3

        # 4. Test saved dynamic pool -> returns latency + geo + orderLeftCount + leasedEndpoint
        test_resp = client.post(f"/desktop/proxies/{pid}/test")
        assert test_resp.status_code == 200, test_resp.text
        test_result = test_resp.json()["result"]
        assert test_result["ok"] is True
        assert test_result["orderLeftCount"] == 65
        assert test_result["leasedEndpoint"] == "198.51.100.21:40001"
        assert test_result["ipv4"] == "198.51.100.21"

        # 5. Test draft with preserved secrets via proxyId (empty providerSecrets)
        draft_test = client.post(
            "/desktop/proxies/test",
            json={
                "proxyId": pid,
                "sourceType": "dynamic_pool",
                "providerKind": "kdl_dps",
                "protocol": "socks5",
                "poolConfig": {"poolSize": 3, "ttlSeconds": 1680},
                "providerSecrets": {},
            },
        )
        assert draft_test.status_code == 200, draft_test.text
        assert draft_test.json()["result"]["ok"] is True
        assert draft_test.json()["result"]["orderLeftCount"] == 65

        # 6. Clear pool via API
        clr_resp = client.post(f"/desktop/proxies/{pid}/pool/clear")
        assert clr_resp.status_code == 200
        assert clr_resp.json()["poolStatus"]["activeCount"] == 0

        # 7. Refill, then verify PUT update & batch disable automatically clear pool
        assert client.post(f"/desktop/proxies/{pid}/pool/refresh").json()["poolStatus"]["activeCount"] == 3
        upd_resp = client.put(f"/desktop/proxies/{pid}", json={"name": "快代理测试池-已改名"})
        assert upd_resp.status_code == 200
        assert upd_resp.json()["proxy"]["poolStatus"]["activeCount"] == 0

        assert client.post(f"/desktop/proxies/{pid}/pool/refresh").json()["poolStatus"]["activeCount"] == 3
        dis_resp = client.post("/desktop/proxies/batch/enabled", json={"ids": [pid], "enabled": False})
        assert dis_resp.status_code == 200
        disabled_px = next(p for p in dis_resp.json()["proxies"] if p["id"] == pid)
        assert disabled_px["enabled"] is False
        assert disabled_px["poolStatus"]["activeCount"] == 0

        # 8. Delete clears pool cleanly
        del_resp = client.delete(f"/desktop/proxies/{pid}")
        assert del_resp.status_code == 200
        assert app.state.dynamic_proxy_pool.get_pool_status(pid)["activeCount"] == 0


@pytest.mark.asyncio
async def test_code_flow_ctx_http_per_request_rotate_and_retry_eviction(tmp_path: Path) -> None:
    store = DesktopStore(data_dir=tmp_path / "cf_http_data")

    # Spin up 3 local forward HTTP proxies:
    # - proxy_a: healthy (tag="A")
    # - proxy_b: healthy (tag="B")
    # - proxy_407: returns HTTP 407 to trigger active failure eviction + retry rotation!
    recorded: list[str] = []
    srv_a, port_a = _start_local_http_proxy_server(tag="A", recorded_requests=recorded)
    srv_b, port_b = _start_local_http_proxy_server(tag="B", recorded_requests=recorded)
    srv_407, port_407 = _start_local_http_proxy_server(tag="BAD407", status_override=407, recorded_requests=recorded)
    dead_port = _find_unused_local_port()

    try:
        # Provider mock returning deterministic proxy lists based on fetch URL path
        fetch_seq = {"retry": 0, "rotate": 0}

        def _provider_handler(request: httpx.Request) -> httpx.Response:
            path = urlsplit(str(request.url)).path
            if path == "/per-request":
                return httpx.Response(200, text=f"127.0.0.1:{port_a}\n127.0.0.1:{port_b}\n")
            if path == "/retry-407":
                fetch_seq["retry"] += 1
                if fetch_seq["retry"] == 1:
                    return httpx.Response(200, text=f"127.0.0.1:{port_407}\n")
                return httpx.Response(200, text=f"127.0.0.1:{port_b}\n")
            if path == "/retry-connect":
                fetch_seq["rotate"] += 1
                if fetch_seq["rotate"] == 1:
                    return httpx.Response(200, text=f"127.0.0.1:{dead_port}\n")
                return httpx.Response(200, text=f"127.0.0.1:{port_a}\n")
            return httpx.Response(404)

        pool_mgr = DynamicProxyPoolManager(
            store=store,
            http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_provider_handler)),
        )

        px_rr = store.create_proxy(
            name="rr_pool",
            source_type="dynamic_pool",
            provider_kind="generic_http_api",
            protocol="http",
            pool_config={
                "fetchUrl": "http://mock-provider.local/per-request",
                "responseFormat": "text_lines",
                "poolSize": 2,
                "rotationPolicy": "per_request",
            },
        )
        px_407 = store.create_proxy(
            name="retry_407_pool",
            source_type="dynamic_pool",
            provider_kind="generic_http_api",
            protocol="http",
            pool_config={
                "fetchUrl": "http://mock-provider.local/retry-407",
                "responseFormat": "text_lines",
                "poolSize": 1,
                "rotationPolicy": "sticky_session",
            },
        )
        px_conn = store.create_proxy(
            name="retry_conn_pool",
            source_type="dynamic_pool",
            provider_kind="generic_http_api",
            protocol="http",
            pool_config={
                "fetchUrl": "http://mock-provider.local/retry-connect",
                "responseFormat": "text_lines",
                "poolSize": 1,
                "rotationPolicy": "sticky_session",
            },
        )

        wf = {
            "kind": "code_flow",
            "id": "wf_dyn_http_test",
            "name": "Dynamic HTTP Proxy Test",
            "browserMode": "none",
            "entryCode": """
def run(ctx):
    # 1. per_request pool rotates across proxies A and B (not frozen in _proxy_cache)
    r1 = ctx.http.get("http://example.test/one", proxy_profile="rr_pool")
    r2 = ctx.http.get("http://example.test/two", proxy_profile="rr_pool")
    p1 = r1.json()["proxy"]
    p2 = r2.json()["proxy"]

    # 2. HTTP 407 on sticky pool triggers report_failure + fresh IP on retry
    r_407 = ctx.http.get("http://example.test/auth", proxy_profile="retry_407_pool", retries=1, backoff_factor=0.01)

    # 3. ConnectError on dead proxy triggers report_failure + fresh IP on retry
    r_conn = ctx.http.get("http://example.test/conn", proxy_profile="retry_conn_pool", retries=1, backoff_factor=0.01)

    # 4. Explicit ctx.http.rotate_proxy forces a fresh URL
    rotated_url = ctx.http.rotate_proxy("rr_pool")

    ctx.emit("proxy_results", [{
        "p1": p1,
        "p2": p2,
        "retry407_status": r_407.status_code,
        "retry407_proxy": r_407.json()["proxy"],
        "retryConn_status": r_conn.status_code,
        "retryConn_proxy": r_conn.json()["proxy"],
        "rotated_url": rotated_url,
    }])
""",
        }

        runner = CodeFlowRunner(
            store=store,
            proxy_context=ProxyResolverContext(
                resolve_profile=store.resolve_proxy,
                list_enabled_profiles=store.list_enabled_proxies_internal,
                acquire_dynamic=pool_mgr.acquire,
                report_failure=pool_mgr.report_failure,
            ),
            dynamic_proxy_pool=pool_mgr,
        )
        res = await runner.run(wf, dry_run=True, timeout_seconds=30.0)
        assert res.status == "completed", f"run failed: {res.error}\n{res.traceback}"
        rows = res.datasets["proxy_results"]
        assert len(rows) == 1
        row = rows[0]
        assert {row["p1"], row["p2"]} == {"A", "B"}
        assert row["retry407_status"] == 200
        assert row["retry407_proxy"] == "B"
        assert row["retryConn_status"] == 200
        assert row["retryConn_proxy"] == "A"
        assert row["rotated_url"] is not None and "127.0.0.1:" in row["rotated_url"]

        # Verify failed proxies were actively evicted
        assert pool_mgr.get_pool_status(px_407["id"])["evictedCount"] >= 1
        assert pool_mgr.get_pool_status(px_conn["id"])["evictedCount"] >= 1
        assert pool_mgr.get_pool_status(px_rr["id"])["activeCount"] >= 1
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()
        srv_407.shutdown()
        srv_407.server_close()


@pytest.mark.asyncio
async def test_code_flow_browser_dynamic_pool_sticky_switch_rotate_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = DesktopStore(data_dir=tmp_path / "cf_browser_data")
    seq = {"n": 0}
    proxy_password_secret = "Br0wserDynPassSecret77"
    kdl_secret_key = "KdlBr0wserSecretKey88"

    def _kdl_handler(request: httpx.Request) -> httpx.Response:
        del request
        seq["n"] += 1
        n = seq["n"]
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {"proxy_list": [f"198.51.100.{50 + n}:{41000 + n}"], "order_left_count": 200 - n},
            },
        )

    pool_mgr = DynamicProxyPoolManager(
        store=store,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_kdl_handler)),
    )

    dyn_px = store.create_proxy(
        name="browser_kdl_pool",
        source_type="dynamic_pool",
        provider_kind="kdl_dps",
        protocol="socks5",
        username="kdl_br_u",
        password=proxy_password_secret,
        pool_config={"poolSize": 1, "ttlSeconds": 1680, "rotationPolicy": "sticky_session"},
        provider_secrets={"secretId": "demo_br_sid_12", "secretKey": kdl_secret_key},
    )

    recorded_switch_specs: list[ProxySpec | None] = []
    recorded_rotate_specs: list[Any] = []

    class _FakeBrowserProvider:
        kind = "cloakbrowser"
        mode = "launch"
        supports_proxy_override = True
        cdp_ws_url = None

        def validate(self) -> None:
            return None

    class _FakeBrowserSession:
        def __init__(self, session_id: str, provider: Any, headless: bool, artifact_dir: Any) -> None:
            self.session_id = session_id
            self.provider = provider
            self.headless = headless
            self.artifact_dir = artifact_dir
            self.is_started = False
            self.explicit_direct_proxy = False
            self.active_browser_proxy: ProxySpec | None = None
            self.execution_lock = asyncio.Lock()

        async def switch_proxy(self, spec: ProxySpec | None, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            self.active_browser_proxy = spec
            recorded_switch_specs.append(spec)
            return {"ok": True, "proxy": spec.to_summary_dict() if spec else None}

        async def recreate_cloak_identity(self, *, proxy_spec: Any = None, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            recorded_rotate_specs.append(proxy_spec)
            if isinstance(proxy_spec, ProxySpec):
                self.active_browser_proxy = proxy_spec
            return {"ok": True, "proxy": proxy_spec.to_summary_dict() if isinstance(proxy_spec, ProxySpec) else None}

        async def start_preview(self, run_id: str) -> None:
            del run_id

        def clear_preview_source(self, run_id: str) -> None:
            del run_id

        async def close(self) -> None:
            return None

    from backend import code_flow_runner as cfr_mod

    monkeypatch.setattr(cfr_mod, "BrowserSession", _FakeBrowserSession)

    resolved_default = store.resolve_proxy(dyn_px["id"])
    assert resolved_default is not None

    wf = {
        "kind": "code_flow",
        "id": "wf_browser_dyn_proxy",
        "name": "Browser Dynamic Proxy Test",
        "browserMode": "managed",
        "entryCode": """
def run(ctx):
    sw = ctx.browser.switch_proxy("browser_kdl_pool")
    rot = ctx.browser.rotate_identity(proxy_profile="browser_kdl_pool")
    # Also test that emitting/logging accidentally containing secrets gets redacted by SecretRedactor
    ctx.log("secret check: Br0wserDynPassSecret77 KdlBr0wserSecretKey88")
    ctx.emit("browser_proxy_events", [{"switch": sw, "rotate": rot}])
""",
    }

    runner = CodeFlowRunner(
        store=store,
        proxy_context=ProxyResolverContext(
            resolve_profile=store.resolve_proxy,
            list_enabled_profiles=store.list_enabled_proxies_internal,
            default_override=resolved_default,
            acquire_dynamic=pool_mgr.acquire,
            report_failure=pool_mgr.report_failure,
        ),
        dynamic_proxy_pool=pool_mgr,
    )

    res = await runner.run(
        wf,
        dry_run=True,
        runtime={"id": "rt_cloakbrowser", "kind": "cloakbrowser", "connectionMode": "launch", "headless": True},
        browser_provider_factory=lambda *a, **kw: _FakeBrowserProvider(),
        timeout_seconds=30.0,
    )
    assert res.status == "completed", f"run failed: {res.error}\n{res.traceback}"

    # 1. Initial task override acquired IP #1; switch_proxy evicted #1 and acquired IP #2;
    #    rotate_identity evicted #2 and acquired IP #3!
    assert len(recorded_switch_specs) == 2
    assert len(recorded_rotate_specs) == 1
    ep_init = f"{recorded_switch_specs[0].host}:{recorded_switch_specs[0].port}"  # type: ignore[union-attr]
    ep_switch = f"{recorded_switch_specs[1].host}:{recorded_switch_specs[1].port}"  # type: ignore[union-attr]
    ep_rotate = f"{recorded_rotate_specs[0].host}:{recorded_rotate_specs[0].port}"
    assert len({ep_init, ep_switch, ep_rotate}) == 3
    assert recorded_switch_specs[0].protocol == "socks5"  # type: ignore[union-attr]
    assert recorded_switch_specs[0].password == proxy_password_secret  # type: ignore[union-attr]

    # 2. Previous leases were actively evicted
    assert pool_mgr.get_pool_status(dyn_px["id"])["evictedCount"] >= 2

    # 3. Raw proxy password & provider secret key are redacted from logs/outputs!
    logs_blob = json.dumps(res.logs, ensure_ascii=False)
    assert proxy_password_secret not in logs_blob
    assert kdl_secret_key not in logs_blob
    assert "***" in logs_blob


@pytest.mark.asyncio
async def test_task_dispatch_and_local_proxy_bridge_with_dynamic_pool(tmp_path: Path) -> None:
    """Verify Task Center dispatch (`proxyMode='profile'`) and LocalProxyBridge with authenticated dynamic lease."""
    from geefox_actuator.browser.proxy import LocalProxyBridge, needs_local_proxy_bridge_for_cdp, needs_local_socks_bridge

    auth_seen: list[str] = []

    class _AuthHttpProxyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            auth_seen.append(str(self.headers.get("Proxy-Authorization") or ""))
            body = json.dumps({"via": "auth_dynamic_proxy", "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    proxy_srv = ThreadingHTTPServer(("127.0.0.1", 0), _AuthHttpProxyHandler)
    proxy_port = int(proxy_srv.server_address[1])
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()

    try:
        # 1. Verify LocalProxyBridge injects upstream auth for dynamic HTTP & flags SOCKS5 auth
        dyn_socks = ProxySpec(
            protocol="socks5",
            host="127.0.0.1",
            port=proxy_port,
            username="dyn_u",
            password="dyn_secret_pass_99",
        )
        assert needs_local_socks_bridge(dyn_socks) is True
        assert needs_local_proxy_bridge_for_cdp(dyn_socks) is True

        dyn_http = ProxySpec(
            protocol="http",
            host="127.0.0.1",
            port=proxy_port,
            username="dyn_u",
            password="dyn_secret_pass_99",
        )
        assert needs_local_proxy_bridge_for_cdp(dyn_http) is True
        bridge = LocalProxyBridge(dyn_http)
        local_url = await bridge.start()
        try:
            async with httpx.AsyncClient(proxy=local_url, trust_env=False, timeout=5.0) as cli:
                resp = await cli.get("http://example.test/bridge-check")
                assert resp.status_code == 200
                assert resp.json()["via"] == "auth_dynamic_proxy"
        finally:
            await bridge.close()
        expected_b64 = base64.b64encode(b"dyn_u:dyn_secret_pass_99").decode("ascii")
        assert any(hdr == f"Basic {expected_b64}" for hdr in auth_seen)

        # 2. Verify end-to-end Task Center dispatch (`proxyMode='profile'`) with a dynamic pool
        def _mock_provider(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, text=f"127.0.0.1:{proxy_port}\n")

        app = backend_server.create_desktop_app(data_dir=tmp_path / "dispatch_data", dist_dir=REPO_ROOT / "dist-web")
        app.state.dynamic_proxy_pool._http_client_factory = lambda: httpx.AsyncClient(  # noqa: SLF001
            transport=httpx.MockTransport(_mock_provider)
        )

        with TestClient(app) as client:
            attach_csrf(client)
            px_resp = client.post(
                "/desktop/proxies",
                json={
                    "name": "Dispatch Dynamic Pool",
                    "sourceType": "dynamic_pool",
                    "providerKind": "generic_http_api",
                    "protocol": "http",
                    "username": "dyn_u",
                    "password": "dyn_secret_pass_99",
                    "poolConfig": {
                        "fetchUrl": "http://mock-dispatch.local/list",
                        "responseFormat": "text_lines",
                        "poolSize": 2,
                    },
                },
            )
            assert px_resp.status_code == 201
            pid = px_resp.json()["proxy"]["id"]

            rule_resp = client.post(
                "/desktop/rules",
                json={
                    "runtimeId": "rt_none",
                    "workflow": {
                        "kind": "code_flow",
                        "id": "wf_dispatch_dyn",
                        "name": "Dispatch Dynamic Flow",
                        "browserMode": "none",
                        "entryCode": """
def run(ctx):
    r = ctx.http.get("http://example.test/dispatched")
    ctx.emit("dispatch_out", [r.json()])
""",
                    },
                },
            )
            assert rule_resp.status_code == 200, rule_resp.text

            task_resp = client.post(
                "/desktop/tasks/run",
                json={
                    "ruleId": "wf_dispatch_dyn",
                    "proxyMode": "profile",
                    "proxyId": pid,
                },
            )
            assert task_resp.status_code == 202, task_resp.text
            run_id = task_resp.json()["runId"]

            # Poll task until completion
            final_task: dict[str, Any] = {}
            for _ in range(80):
                st_resp = client.get(f"/desktop/tasks/{run_id}")
                assert st_resp.status_code == 200
                final_task = st_resp.json()
                if final_task["status"] in ("completed", "failed", "stopped"):
                    break
                await asyncio.sleep(0.1)

            assert final_task["status"] == "completed", final_task
            assert final_task["datasets"]["dispatch_out"][0]["via"] == "auth_dynamic_proxy"
            # Verify raw password never leaked in task detail
            assert "dyn_secret_pass_99" not in json.dumps(final_task)
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()


async def _start_local_socks5_relay(recorded_targets: list[tuple[str, int]]) -> asyncio.AbstractServer:
    """Minimal no-auth SOCKS5 server forwarding TCP streams for two-hop relay tests."""

    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(16384)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_writer: asyncio.StreamWriter | None = None
        try:
            ver_n = await reader.readexactly(2)
            assert ver_n[0] == 5
            await reader.readexactly(ver_n[1])
            writer.write(b"\x05\x00")
            await writer.drain()

            hdr = await reader.readexactly(4)
            assert hdr[0] == 5 and hdr[1] == 1
            atyp = hdr[3]
            if atyp == 1:
                host = ".".join(str(b) for b in await reader.readexactly(4))
            elif atyp == 3:
                dlen = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(dlen)).decode("utf-8")
            else:
                raise ValueError(f"Unsupported atyp {atyp}")
            port = int.from_bytes(await reader.readexactly(2), "big")
            recorded_targets.append((host, port))

            up_reader, up_writer = await asyncio.open_connection(host, port)
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()

            await asyncio.gather(_pipe(reader, up_writer), _pipe(up_reader, writer))
        except Exception:
            pass
        finally:
            for w in (writer, up_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    return await asyncio.start_server(_handle, "127.0.0.1", 0)


@pytest.mark.asyncio
async def test_dynamic_proxy_pool_pre_relay_two_hop_bridge_and_redaction(tmp_path: Path) -> None:
    """Verify two-hop chaining (LocalProxyBridge -> SOCKS5 relay -> upstream HTTP proxy) + relayProxyUrl validation & redaction."""
    from backend.dynamic_proxy_pool import collect_proxy_profile_secrets
    from geefox_actuator.browser.proxy import LocalProxyBridge, ProxySpec, needs_local_socks_bridge

    relay_targets: list[tuple[str, int]] = []
    relay_srv = await _start_local_socks5_relay(relay_targets)
    relay_port = relay_srv.sockets[0].getsockname()[1]

    recorded_upstream: list[str] = []
    up_srv, up_port = _start_local_http_proxy_server(tag="TWO_HOP_OK", recorded_requests=recorded_upstream)

    try:
        relay_url = f"socks5h://127.0.0.1:{relay_port}"
        spec = ProxySpec(
            protocol="http",
            host="127.0.0.1",
            port=up_port,
            relay_url=relay_url,
            name="Chained Proxy",
        )
        assert needs_local_socks_bridge(spec) is True

        bridge = LocalProxyBridge(spec)
        await bridge.start()
        try:
            async with httpx.AsyncClient(proxy=bridge.local_http_url, timeout=10.0, trust_env=False) as client:
                resp = await client.get("http://example.test/chained-probe")
                assert resp.status_code == 200
                assert resp.json()["proxy"] == "TWO_HOP_OK"
        finally:
            await bridge.close()

        assert ("127.0.0.1", up_port) in relay_targets
        assert any("chained-probe" in req for req in recorded_upstream)

        # Store persistence, validation, and secret redaction for relayProxyUrl
        store = DesktopStore(data_dir=tmp_path / "relay_store")
        prof = store.create_proxy(
            name="Relayed KDL Pool",
            source_type="dynamic_pool",
            provider_kind="kdl_dps",
            protocol="socks5",
            pool_config={
                "baseUrl": "https://dps.kdlapi.com",
                "relayProxyUrl": "socks5h://relay_user:RelaySecretPass99@127.0.0.1:18081",
                "poolSize": 2,
            },
            provider_secrets={"secretId": "sid_relay", "secretKey": "skey_relay_88"},
        )
        assert prof["poolConfig"]["relayProxyUrl"] == "socks5h://relay_user:RelaySecretPass99@127.0.0.1:18081"
        secrets = collect_proxy_profile_secrets(prof)
        assert "RelaySecretPass99" in secrets

        with pytest.raises(ValueError):
            store.create_proxy(
                name="Bad Relay Pool",
                source_type="dynamic_pool",
                provider_kind="kdl_dps",
                protocol="socks5",
                pool_config={"relayProxyUrl": "not-a-valid-proxy-url"},
                provider_secrets={"secretId": "sid_bad", "secretKey": "skey_bad"},
            )

        # End-to-end CodeFlowRunner with relayProxyUrl uses LocalProxyBridge automatically
        def _provider_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, text=f"127.0.0.1:{up_port}\n")

        pool_mgr = DynamicProxyPoolManager(
            store=store,
            http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_provider_handler)),
        )
        store.create_proxy(
            name="relayed_http_pool",
            source_type="dynamic_pool",
            provider_kind="generic_http_api",
            protocol="http",
            pool_config={
                "fetchUrl": "http://mock-relay-provider.local/list",
                "relayProxyUrl": relay_url,
                "responseFormat": "text_lines",
                "poolSize": 1,
            },
        )
        wf = {
            "kind": "code_flow",
            "id": "wf_relayed_pool_test",
            "name": "Relayed Pool Test",
            "browserMode": "none",
            "entryCode": """
def run(ctx):
    r = ctx.http.get("http://example.test/via-relay", proxy_profile="relayed_http_pool")
    ctx.emit("out", [r.json()])
""",
        }
        runner = CodeFlowRunner(
            store=store,
            proxy_context=ProxyResolverContext(
                resolve_profile=store.resolve_proxy,
                list_enabled_profiles=store.list_enabled_proxies_internal,
                acquire_dynamic=pool_mgr.acquire,
                report_failure=pool_mgr.report_failure,
            ),
            dynamic_proxy_pool=pool_mgr,
        )
        res = await runner.run(wf, dry_run=True, timeout_seconds=30.0)
        assert res.status == "completed", f"run failed: {res.error}\n{res.traceback}"
        assert res.datasets["out"][0]["proxy"] == "TWO_HOP_OK"
    finally:
        relay_srv.close()
        await relay_srv.wait_closed()
        up_srv.shutdown()
        up_srv.server_close()


@pytest.mark.asyncio
async def test_local_proxy_bridge_close_does_not_deadlock_with_open_keepalive_client() -> None:
    """Regression: Python 3.12 Server.wait_closed() must not deadlock when Chromium holds an open proxy socket."""
    from geefox_actuator.browser.proxy import LocalProxyBridge

    # Target echo server that keeps the TCP stream open indefinitely after CONNECT
    async def _hold_open(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(1024)
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()

    # Minimal local HTTP proxy that accepts CONNECT to our hold-open target
    hold_srv = await asyncio.start_server(_hold_open, "127.0.0.1", 0)
    hold_port = hold_srv.sockets[0].getsockname()[1]

    async def _connect_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_w: asyncio.StreamWriter | None = None
        try:
            await reader.readuntil(b"\r\n\r\n")
            up_r, up_w = await asyncio.open_connection("127.0.0.1", hold_port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(60.0)
            del up_r
        except Exception:
            pass
        finally:
            writer.close()
            if up_w is not None:
                up_w.close()

    up_proxy_srv = await asyncio.start_server(_connect_proxy, "127.0.0.1", 0)
    up_proxy_port = up_proxy_srv.sockets[0].getsockname()[1]

    bridge = LocalProxyBridge(ProxySpec(protocol="http", host="127.0.0.1", port=up_proxy_port))
    await bridge.start()
    c_writer: asyncio.StreamWriter | None = None
    try:
        # Simulate Chromium opening a CONNECT tunnel and holding it open while bridge.close() is called
        c_reader, c_writer = await asyncio.open_connection("127.0.0.1", bridge.port)
        c_writer.write(f"CONNECT 127.0.0.1:{hold_port} HTTP/1.1\r\nHost: 127.0.0.1:{hold_port}\r\n\r\n".encode())
        await c_writer.drain()
        reply = await asyncio.wait_for(c_reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        assert b"200 Connection Established" in reply

        # MUST return promptly (< 2s) instead of deadlocking forever on Server.wait_closed()
        await asyncio.wait_for(bridge.close(), timeout=2.0)
        assert bridge.port == 0
    finally:
        if c_writer is not None:
            c_writer.close()
        up_proxy_srv.close()
        hold_srv.close()


@pytest.mark.asyncio
async def test_profile_context_close_force_kills_wedged_playwright_driver_tree(tmp_path: Path) -> None:
    """Regression: when playwright.stop() hangs/times out, _ProfileContext.close() must kill driver + child subtree and remove ephemeral_dir."""
    import os
    import sys
    from backend.runtime_providers import _ProfileContext

    eph_dir = tmp_path / "cloak-orphan-test"
    eph_dir.mkdir(parents=True, exist_ok=True)
    (eph_dir / "marker.txt").write_text("alive", encoding="utf-8")

    # Spawn a dummy parent process that spawns a sleeping child process (simulating run-driver -> chrome)
    child_pid_file = tmp_path / "child.pid"
    script = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(child_pid_file)!r}, 'w').write(str(p.pid)); "
        "time.sleep(60)"
    )
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", script)
    try:
        for _ in range(40):
            if child_pid_file.exists() and child_pid_file.read_text(encoding="utf-8").strip().isdigit():
                break
            await asyncio.sleep(0.05)
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

        class _FakeTransport:
            _proc = proc

        class _FakeClient:
            _transport = _FakeTransport()

        class _FakeCM:
            _client = _FakeClient()

            async def __aexit__(self, *args: Any) -> None:
                # Simulate wedged playwright.stop()
                raise RuntimeError("simulated stop hang")

        cm = _FakeCM()

        class _FakePlaywright:
            stop = cm.__aexit__

        class _FakeContext:
            async def close(self) -> None:
                raise RuntimeError("simulated context close failure")

        pctx = _ProfileContext(
            playwright=_FakePlaywright(),  # type: ignore[arg-type]
            context=_FakeContext(),  # type: ignore[arg-type]
            options={},
            ephemeral_dir=eph_dir,
            isolated=True,
        )
        await asyncio.wait_for(pctx.close(), timeout=5.0)

        assert proc.returncode is not None
        assert not eph_dir.exists()
        # Child process must also be dead (give kernel brief moment to reap)
        for _ in range(20):
            try:
                os.kill(child_pid, 0)
                await asyncio.sleep(0.05)
            except ProcessLookupError:
                break
        else:
            pytest.fail(f"Orphan child PID {child_pid} survived _ProfileContext.close()")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()




