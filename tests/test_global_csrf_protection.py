"""Global CSRF protection matrix, in-process MCP boundary, client auto-CSRF, and frontend static guard."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import re
import secrets
import sys
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))

from backend.review_auth import CSRF, INTERNAL_MCP_SCOPE_KEY
from backend.server import create_desktop_app
from product_hub_mcp.client import ProductHubApiError, ProductHubClient
from scripts.migrate_lxa_to_code_flows import _request_with_csrf


class _CleanTestClientTransport(httpx.AsyncBaseTransport):
    """Async httpx transport backed by a clean Starlette TestClient with zero preloaded CSRF headers."""

    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        headers = dict(request.headers)
        content = await request.aread()

        def _send() -> httpx.Response:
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

        return await asyncio.to_thread(_send)


class _SyncCleanTestClientTransport(httpx.BaseTransport):
    """Sync httpx transport backed by a clean Starlette TestClient."""

    def __init__(self, tc: TestClient) -> None:
        self._tc = tc

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        resp = self._tc.request(
            request.method,
            path,
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.multi_items()),
            content=resp.content,
            request=request,
        )


def _sample_code_flow(rule_id: str = "wf_csrf_test") -> dict[str, Any]:
    return {
        "kind": "code_flow",
        "version": "1.0",
        "id": rule_id,
        "name": "CSRF Test Flow",
        "description": "Synthetic test flow",
        "browserMode": "none",
        "inputs": [],
        "entryCode": "def run(ctx):\n    ctx.emit('csrf_ds', {'k': 'v'})\n",
    }


def _snapshot_state(app: Any) -> dict[str, Any]:
    store = app.state.desktop_store
    return {
        "rules": [r["id"] for r in store.list_rules()],
        "proxies": [p["id"] for p in store.list_proxies()],
        "secrets": [s["name"] for s in store.list_secret_profiles()],
        "modules": [m["name"] for m in store.list_shared_modules()],
        "schedules": [s["id"] for s in store.list_schedules()["schedules"]],
        "targets": [t["id"] for t in store.list_output_targets()],
    }


# ---------------------------------------------------------------------------
# 1. Global `/desktop/csrf-token` alias endpoint
# ---------------------------------------------------------------------------


def test_global_csrf_token_endpoint_and_alias_parity(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data")
    with TestClient(app) as tc:
        r1 = tc.get("/desktop/csrf-token")
        assert r1.status_code == 200
        assert r1.headers.get("cache-control") == "no-store"
        tok1 = r1.json()["csrfToken"]
        assert tok1 and tc.cookies.get(CSRF) == tok1

        # Rewritten `/api/actuator/desktop/csrf-token` returns the same valid token
        r2 = tc.get("/api/actuator/desktop/csrf-token")
        assert r2.status_code == 200
        assert r2.headers.get("cache-control") == "no-store"
        assert r2.json()["csrfToken"] == tok1

        # Existing `/desktop/product-intel/csrf-token` stays compatible and shares the exact same cookie
        r3 = tc.get("/desktop/product-intel/csrf-token")
        assert r3.status_code == 200
        assert r3.json()["csrfToken"] == tok1

        # Token obtained from `/desktop/csrf-token` authorizes writes across both desktop and product-intel
        w_desktop = tc.post(
            "/desktop/rules",
            json={"workflow": _sample_code_flow("wf_alias_ok"), "runtimeId": "rt_none"},
            headers={"X-Product-Hub-CSRF": tok1},
        )
        assert w_desktop.status_code == 200, w_desktop.text

        w_validate = tc.post(
            "/api/actuator/validate",
            json={"workflow": _sample_code_flow("wf_alias_ok")},
            headers={"X-Product-Hub-CSRF": tok1},
        )
        assert w_validate.status_code != 403


# ---------------------------------------------------------------------------
# 2. Full-module write endpoint attack matrix (zero bypass + zero DB mutation)
# ---------------------------------------------------------------------------


GLOBAL_WRITE_ENDPOINTS: list[tuple[str, str, dict[str, Any] | None]] = [
    # Desktop rules & code flows
    ("POST", "/desktop/rules", {"workflow": _sample_code_flow("wf_atk_1"), "runtimeId": "rt_none"}),
    ("PUT", "/desktop/rules/wf_atk_1", {"workflow": _sample_code_flow("wf_atk_1"), "runtimeId": "rt_none"}),
    ("DELETE", "/desktop/rules/wf_atk_1", None),
    ("POST", "/desktop/code-flows/dry-run", {"workflow": _sample_code_flow("wf_atk_1")}),
    # Tasks & settings
    ("POST", "/desktop/tasks/run", {"ruleId": "wf_atk_1"}),
    ("POST", "/desktop/tasks/stop-all", None),
    ("PUT", "/desktop/tasks/settings", {"maxParallel": 4}),
    # Schedules
    ("POST", "/desktop/schedules", {"ruleId": "wf_atk_1", "name": "atk", "triggerType": "interval", "intervalMinutes": 60}),
    ("POST", "/desktop/schedules/preview", {"triggerType": "interval", "intervalMinutes": 60}),
    # Secret profiles
    ("POST", "/desktop/secrets", {"name": "atk_sec", "fields": {"token": "abc"}}),
    ("PUT", "/desktop/secrets/atk_sec", {"fields": {"token": "abc"}}),
    ("DELETE", "/desktop/secrets/atk_sec", None),
    # Shared modules
    ("PUT", "/desktop/shared-modules/atk_mod", {"code": "X = 1\n"}),
    ("DELETE", "/desktop/shared-modules/atk_mod", None),
    # Data center
    ("POST", "/desktop/data/records/delete", {"ids": ["rec_1"]}),
    ("POST", "/desktop/data/records/export", {"format": "json"}),
    ("POST", "/desktop/data/records/redeliver", {"ids": ["rec_1"], "targetId": "t1"}),
    # Proxies
    ("POST", "/desktop/proxies", {"name": "atk_proxy", "protocol": "http", "host": "127.0.0.1", "port": 8080}),
    ("POST", "/desktop/proxies/test-all", None),
    ("POST", "/desktop/proxies/batch/delete", {"ids": ["p1"]}),
    # Storage & output targets
    ("PUT", "/desktop/storage", {"engine": "sqlite"}),
    ("POST", "/desktop/storage/test", {"engine": "sqlite"}),
    ("POST", "/desktop/output-targets", {"name": "atk_target", "kind": "webhook", "config": {"url": "https://example.invalid"}}),
    ("POST", "/desktop/output-targets/test", {"kind": "webhook", "config": {"url": "https://example.invalid"}}),
    # Runtimes, extension bridge, GeoIP, HTTP probe
    ("PUT", "/desktop/runtimes/rt_none", {"name": "hacked"}),
    ("POST", "/desktop/runtimes/rt_none/default", None),
    ("POST", "/desktop/runtimes/rt_none/probe", None),
    ("POST", "/desktop/extension/pair", {"lang": "zh-CN"}),
    ("POST", "/desktop/extension/disconnect", None),
    ("POST", "/desktop/geoip/download", None),
    ("DELETE", "/desktop/geoip/download", None),
    ("DELETE", "/desktop/geoip/database", None),
    ("POST", "/desktop/probe/http", {"url": "http://127.0.0.1:9/test"}),
    # Actuator direct & `/api/actuator/*` rewritten paths
    ("POST", "/runs", {"workflow": {}}),
    ("POST", "/api/actuator/runs/stream", {"workflow": {}}),
    ("POST", "/runs/req_fake/stop", None),
    ("POST", "/sessions", {"headless": True}),
    ("DELETE", "/api/actuator/sessions/sess_fake", None),
    ("PUT", "/api/actuator/sessions/sess_fake/leases/lease_1", None),
    ("DELETE", "/api/actuator/sessions/sess_fake/leases/lease_1", None),
    ("PATCH", "/node-manager/packages/pkg_fake/enabled", {"enabled": False}),
    ("PUT", "/api/actuator/node-manager/configs/ai.llm/profiles/new", {"name": "atk", "values": {}}),
    ("POST", "/node-packages/inspect", None),
    ("POST", "/api/actuator/node-packages", {}),
    ("POST", "/human-checkpoints/cp_fake/resolve", {"action": "cancel"}),
    ("POST", "/api/actuator/validate", {}),
]


def test_global_write_endpoints_block_all_csrf_attack_vectors(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data")
    with TestClient(app) as tc:
        before = _snapshot_state(app)

        # Acquire a legitimate token to craft mismatch/origin/expired attacks
        valid_token = tc.get("/desktop/csrf-token").json()["csrfToken"]
        local_subject = hashlib.sha256(b"local:unauthenticated").hexdigest()[:32]
        expired_token = app.state.review_auth.issue(local_subject, now=0)
        forged_token = "v1." + "a" * 32 + "." + "b" * 32 + ".9999999999." + "c" * 64

        attack_cases: list[tuple[str, dict[str, str], str]] = [
            ("missing_both", {"Cookie": ""}, "csrf_token_invalid"),
            ("missing_header", {"Cookie": f"{CSRF}={valid_token}"}, "csrf_token_invalid"),
            ("cookie_header_mismatch", {"Cookie": f"{CSRF}={valid_token}", "X-Product-Hub-CSRF": forged_token}, "csrf_token_invalid"),
            ("forged_double_submit", {"Cookie": f"{CSRF}={forged_token}", "X-Product-Hub-CSRF": forged_token}, "csrf_token_invalid"),
            ("expired_token", {"Cookie": f"{CSRF}={expired_token}", "X-Product-Hub-CSRF": expired_token}, "csrf_token_invalid"),
            (
                "cross_origin",
                {"Cookie": f"{CSRF}={valid_token}", "X-Product-Hub-CSRF": valid_token, "Origin": "https://evil.example"},
                "csrf_origin_mismatch",
            ),
            (
                "null_origin",
                {"Cookie": f"{CSRF}={valid_token}", "X-Product-Hub-CSRF": valid_token, "Origin": "null"},
                "csrf_origin_mismatch",
            ),
            (
                "cross_site_fetch_metadata",
                {"Cookie": f"{CSRF}={valid_token}", "X-Product-Hub-CSRF": valid_token, "Sec-Fetch-Site": "cross-site"},
                "csrf_cross_site_blocked",
            ),
            (
                "cross_referer",
                {"Cookie": f"{CSRF}={valid_token}", "X-Product-Hub-CSRF": valid_token, "Referer": "https://evil.example/form"},
                "csrf_referer_mismatch",
            ),
            # Spoofed internal MCP headers cannot bypass CSRF
            (
                "spoofed_internal_header",
                {
                    "Cookie": "",
                    "X-Ph-Internal-Mcp": "1",
                    INTERNAL_MCP_SCOPE_KEY: "1",
                },
                "csrf_token_invalid",
            ),
        ]

        # 1) Every endpoint in the full matrix blocks missing token & cross-site attacks
        for method, path, body in GLOBAL_WRITE_ENDPOINTS:
            r_missing = tc.request(method, path, json=body, headers={"Cookie": ""})
            assert r_missing.status_code == 403, (method, path, r_missing.status_code, r_missing.text)
            assert r_missing.json()["detail"]["code"] == "csrf_token_invalid", (method, path, r_missing.json())

            r_evil = tc.request(
                method,
                path,
                json=body,
                headers={
                    "Cookie": f"{CSRF}={valid_token}",
                    "X-Product-Hub-CSRF": valid_token,
                    "Origin": "https://evil.example",
                },
            )
            assert r_evil.status_code == 403, (method, path, r_evil.status_code, r_evil.text)
            assert r_evil.json()["detail"]["code"] == "csrf_origin_mismatch", (method, path, r_evil.json())

        # 2) All 10 attack vectors across representative desktop & actuator write routes
        representative = [
            ("POST", "/desktop/rules", {"workflow": _sample_code_flow("wf_rep"), "runtimeId": "rt_none"}),
            ("POST", "/desktop/tasks/stop-all", None),
            ("POST", "/desktop/proxies", {"name": "rep_proxy", "protocol": "http", "host": "127.0.0.1", "port": 8080}),
            ("PUT", "/desktop/shared-modules/rep_mod", {"code": "X = 1\n"}),
            ("POST", "/api/actuator/sessions", {"headless": True}),
            ("PATCH", "/api/actuator/node-manager/packages/pkg_fake/enabled", {"enabled": False}),
            ("POST", "/api/actuator/validate", {}),
        ]
        for method, path, body in representative:
            for label, hdrs, expected_code in attack_cases:
                resp = tc.request(method, path, json=body, headers=hdrs)
                assert resp.status_code == 403, (label, method, path, resp.status_code, resp.text)
                assert resp.json()["detail"]["code"] == expected_code, (label, method, path, resp.json())

        # 3) Zero database/state tampering after the entire attack matrix
        assert _snapshot_state(app) == before


def test_proxy_authenticated_cross_user_csrf_subject_mismatch_on_non_pi_writes(tmp_path: Path):
    secret = secrets.token_hex(32)
    app = create_desktop_app(data_dir=tmp_path / "data", auth_mode="proxy_authenticated", proxy_secret=secret)
    with TestClient(app) as tc:
        alice_proxy = {"X-Product-Hub-Proxy-Secret": secret, "X-Product-Hub-Remote-User": "alice"}
        bob_proxy = {"X-Product-Hub-Proxy-Secret": secret, "X-Product-Hub-Remote-User": "bob"}

        # Anonymous or spoofed request without secret -> 401
        r_unauth = tc.post("/desktop/tasks/stop-all", headers={"X-Product-Hub-Remote-User": "alice"})
        assert r_unauth.status_code == 401
        assert r_unauth.json()["detail"]["code"] == "untrusted_proxy_header"

        # Fetch bob's genuine CSRF token
        r_bob = tc.get("/desktop/csrf-token", headers=bob_proxy)
        assert r_bob.status_code == 200
        bob_token = r_bob.json()["csrfToken"]

        # Alice tries to write to non-product-intel routes using Bob's CSRF token -> 403 csrf_subject_mismatch
        for method, path, body in (
            ("POST", "/desktop/rules", {"workflow": _sample_code_flow("wf_xuser"), "runtimeId": "rt_none"}),
            ("POST", "/desktop/tasks/stop-all", None),
            ("POST", "/api/actuator/sessions", {"headless": True}),
            ("PUT", "/desktop/shared-modules/xuser_mod", {"code": "X = 1\n"}),
        ):
            resp = tc.request(
                method,
                path,
                json=body,
                headers={
                    **alice_proxy,
                    "Cookie": f"{CSRF}={bob_token}",
                    "X-Product-Hub-CSRF": bob_token,
                },
            )
            assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
            assert resp.json()["detail"]["code"] == "csrf_subject_mismatch", (method, path, resp.json())

        # Alice with her own token succeeds
        r_alice = tc.get("/desktop/csrf-token", headers={**alice_proxy, "Cookie": ""})
        assert r_alice.status_code == 200
        alice_token = r_alice.json()["csrfToken"]
        assert alice_token != bob_token

        r_ok = tc.post(
            "/desktop/rules",
            json={"workflow": _sample_code_flow("wf_alice_ok"), "runtimeId": "rt_none"},
            headers={**alice_proxy, "Cookie": f"{CSRF}={alice_token}", "X-Product-Hub-CSRF": alice_token},
        )
        assert r_ok.status_code == 200, r_ok.text


# ---------------------------------------------------------------------------
# 3. In-process MCP channel works in both modes and strictly blocks `/review/*`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local_unauthenticated", "proxy_authenticated"])
async def test_inprocess_mcp_channel_allows_tools_and_blocks_review_routes(tmp_path: Path, mode: str):
    secret = secrets.token_hex(32) if mode == "proxy_authenticated" else None
    app = create_desktop_app(data_dir=tmp_path / "data", auth_mode=mode, proxy_secret=secret)
    mcp_client: ProductHubClient = app.state.internal_mcp_client

    # Standard MCP desktop read & write operations succeed in both auth modes
    rules_before = await mcp_client.request_json("GET", "/desktop/rules")
    assert "rules" in rules_before

    saved = await mcp_client.request_json(
        "POST",
        "/desktop/rules",
        json_body={"workflow": _sample_code_flow("wf_inproc_mcp"), "runtimeId": "rt_none"},
    )
    assert saved["id"] == "wf_inproc_mcp"

    mod = await mcp_client.save_shared_module("inproc_mod", code="VALUE = 42\n", description="inproc")
    assert mod["name"] == "inproc_mod"

    deleted = await mcp_client.request_json("DELETE", "/desktop/rules/wf_inproc_mcp")
    assert deleted.get("deleted") == "wf_inproc_mcp"

    # In-process MCP is strictly forbidden from touching any attribute-center review/release endpoint
    for method, review_path in (
        ("GET", "/desktop/product-intel/review/status"),
        ("POST", "/desktop/product-intel/review/decisions"),
        ("POST", "/desktop/product-intel/review/concepts"),
        ("POST", "/desktop/product-intel/review/releases"),
        ("POST", "/desktop/product-intel/review/releases/preview"),
        ("POST", "/desktop/product-intel/review/spot-check"),
        ("POST", "/api/actuator/desktop/product-intel/review/decisions"),
        ("POST", "/desktop/product-intel/a/../review/decisions"),
    ):
        with pytest.raises(ProductHubApiError) as exc_info:
            await mcp_client.request_json(method, review_path, json_body={})
        assert exc_info.value.status_code == 403, (mode, method, review_path, exc_info.value)
        assert "mcp_review_forbidden" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 4. Out-of-process HTTP Python clients auto-fetch & auto-retry CSRF
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_product_hub_client_auto_csrf_and_403_single_retry(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data")
    with TestClient(app) as tc:
        client = ProductHubClient(base_url="http://testserver", transport=_CleanTestClientTransport(tc))

        # Cold write: automatically acquires token from `/desktop/csrf-token` and succeeds
        saved = await client.save_shared_module("auto_csrf_mod", code="X = 1\n", description="auto")
        assert saved["name"] == "auto_csrf_mod"
        assert client._csrf_token

        # Inject a stale/expired token and verify automatic 403 refresh + single retry
        local_subject = hashlib.sha256(b"local:unauthenticated").hexdigest()[:32]
        stale = app.state.review_auth.issue(local_subject, now=0)
        client._csrf_token = stale

        updated = await client.save_shared_module("auto_csrf_mod", code="X = 2\n", description="retried")
        assert updated["version"] == 2
        assert client._csrf_token and client._csrf_token != stale

        # Bytes write endpoint (`request_bytes`) also carries CSRF transparently
        app.state.desktop_store.insert_emitted_records(
            run_id="run_csrf_seed",
            rule_id="wf_seed",
            rule_name="Seed",
            node_id="emit_1",
            dataset_name="csrf_export_ds",
            items=[{"sku": "S1", "price": 99}],
        )
        raw_bytes, _ = await client.request_bytes(
            "POST",
            "/desktop/data/records/export",
            json_body={"datasetName": "csrf_export_ds", "format": "json"},
        )
        assert b"S1" in raw_bytes

        await client.delete_shared_module("auto_csrf_mod")


def test_lxa_migration_client_helper_auto_csrf_and_retry(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data")
    with TestClient(app) as tc:
        with httpx.Client(base_url="http://testserver", transport=_SyncCleanTestClientTransport(tc), trust_env=False) as hc:
            r1 = _request_with_csrf(hc, "PUT", "/desktop/shared-modules/mig_csrf_mod", json={"code": "A = 1\n"})
            assert r1.status_code == 200, r1.text

            # Inject expired cookie and ensure single retry refreshes automatically
            local_subject = hashlib.sha256(b"local:unauthenticated").hexdigest()[:32]
            expired = app.state.review_auth.issue(local_subject, now=0)
            hc.cookies.delete(CSRF)
            hc.cookies.set(CSRF, expired)
            r2 = _request_with_csrf(hc, "PUT", "/desktop/shared-modules/mig_csrf_mod", json={"code": "A = 2\n"})
            assert r2.status_code == 200, r2.text
            assert hc.cookies.get(CSRF) != expired


# ---------------------------------------------------------------------------
# 5. Static guard: no unguarded bare `fetch(` anywhere in frontend TS/TSX
# ---------------------------------------------------------------------------


_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
)
_BARE_FETCH_RE = re.compile(r"(?<![A-Za-z0-9_$.])fetch\s*\(")
_BYPASS_HTTP_RE = re.compile(r"\b(?:window|globalThis|self)\.fetch\s*\(|\bnavigator\.sendBeacon\s*\(|\bnew\s+XMLHttpRequest\s*\(")


def test_frontend_static_guard_no_bare_fetch_bypass():
    allowed_bare_fetch = {Path("web/src/csrfClient.ts")}
    violations: list[str] = []
    scanned = 0

    for root_dir in (REPO_ROOT / "web/src", REPO_ROOT / "web/orchestrator/src"):
        assert root_dir.is_dir(), f"Missing frontend source directory: {root_dir}"
        for path in sorted(root_dir.rglob("*")):
            if path.suffix not in (".ts", ".tsx"):
                continue
            scanned += 1
            rel = path.relative_to(REPO_ROOT)
            raw = path.read_text(encoding="utf-8")
            # Replace comments & plain quoted strings with spaces preserving line counts
            stripped = _COMMENT_OR_STRING_RE.sub(lambda m: "\n" * m.group(0).count("\n"), raw)

            if rel not in allowed_bare_fetch:
                for match in _BARE_FETCH_RE.finditer(stripped):
                    line_no = stripped.count("\n", 0, match.start()) + 1
                    violations.append(f"{rel}:{line_no}: bare fetch() call bypasses csrfFetch")
            for match in _BYPASS_HTTP_RE.finditer(stripped):
                line_no = stripped.count("\n", 0, match.start()) + 1
                violations.append(f"{rel}:{line_no}: forbidden HTTP bypass ({match.group(0).strip()})")

    assert scanned >= 30, f"Expected to scan >= 30 frontend TS/TSX files, got {scanned}"
    assert not violations, "Frontend CSRF static guard violations:\n" + "\n".join(violations)
