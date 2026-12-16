"""Integration tests for the standalone Product Hub FastAPI backend."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
from csrf_test_helpers import attach_csrf
import pytest

import backend.server as backend_server
from backend.server import create_desktop_app
from geefox_actuator.browser.provider import StandardPlaywrightProvider

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def probe_http_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/jsonp"):
                body = b'jQuery123({"data":{"klines":["2026-12-01,10,11,12,9,100","2026-12-02,11,12,13,10,200"]}});'
                ctype = "application/javascript; charset=utf-8"
            elif self.path.startswith("/json"):
                body = json.dumps({
                    "total": 2,
                    "page": 1,
                    "data": {
                        "items": [
                            {"id": "a1", "symbol": "600519", "close": 1500.5},
                            {"id": "a2", "symbol": "000001", "close": 12.34},
                        ]
                    },
                }).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            elif self.path.startswith("/csv"):
                body = b"date,symbol,close\n2026-12-01,AAPL,225.5\n2026-12-02,AAPL,227.0\n"
                ctype = "text/csv; charset=utf-8"
            else:
                body = b"ok"
                ctype = "text/plain"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _wait_task_done(client: TestClient, run_id: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/desktop/tasks/{run_id}")
        assert resp.status_code == 200
        last = resp.json()
        if last.get("status") in ("completed", "failed", "stopped"):
            return last
        time.sleep(0.1)
    raise AssertionError(f"Task {run_id} did not finish in time: {last}")


def test_backend_web_hosting_bootstrap_probe_tasks_schedules_data_and_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe_http_server: str,
):
    monkeypatch.setattr(StandardPlaywrightProvider, "start", lambda self: (_ for _ in ()).throw(AssertionError("No browser allowed")))
    monkeypatch.setattr(backend_server, "create_provider_from_profile", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No browser provider allowed")))

    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        # 1. Compiled Web SPA + Bootstrap + Revision
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers["content-type"]
        assert '<div id="root">' in index_resp.text

        boot = client.get("/desktop/bootstrap")
        assert boot.status_code == 200
        boot_json = boot.json()
        assert "rules" in boot_json and "runtimes" in boot_json and "revision" in boot_json
        rev0 = client.get("/desktop/revision").json()["revision"]

        # 2. HTTP Probe (JSON, JSONP, CSV)
        p_json = client.post("/desktop/probe/http", json={"url": f"{probe_http_server}/json"}).json()
        assert p_json["ok"] is True
        assert p_json["format"] == "json"
        assert any(arr["path"] == "data.items" and arr["length"] == 2 for arr in p_json["detectedListPaths"])
        assert "total" in p_json["paginationHints"]["bodyFields"]

        p_jsonp = client.post("/desktop/probe/http", json={"url": f"{probe_http_server}/jsonp"}).json()
        assert p_jsonp["ok"] is True
        assert p_jsonp["format"] == "jsonp"
        assert any(arr["path"] == "data.klines" and arr["length"] == 2 for arr in p_jsonp["detectedListPaths"])

        p_csv = client.post("/desktop/probe/http", json={"url": f"{probe_http_server}/csv"}).json()
        assert p_csv["ok"] is True
        assert p_csv["format"] == "csv"
        assert p_csv["sampleRecords"][0]["symbol"] == "AAPL"

        # 3. Rule save bumps revision & notifies broadcaster
        wf = {
            "version": "1.0",
            "id": "wf_backend_api_test",
            "name": "Backend API Test Flow",
            "settings": {"browserMode": "none"},
            "nodes": [
                {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 80, "y": 160}, "config": {}},
                {
                    "id": "fetch",
                    "slug": "fetch",
                    "type": "net.http_request",
                    "label": "Fetch",
                    "position": {"x": 320, "y": 160},
                    "config": {"method": "GET", "url": f"{probe_http_server}/json", "inheritBrowserSession": False},
                },
                {
                    "id": "emit",
                    "slug": "emit",
                    "type": "output.emit",
                    "label": "Emit",
                    "position": {"x": 560, "y": 160},
                    "config": {
                        "source": {"$kind": "ref", "path": "fetch.json.data.items"},
                        "datasetName": "backend_quotes",
                        "outputTargets": ["local_db"],
                        "dedupeKey": "id",
                    },
                },
            ],
            "edges": [
                {"id": "e1", "source": "start", "target": "fetch"},
                {"id": "e2", "source": "fetch", "target": "emit"},
            ],
        }
        saved = client.post("/desktop/rules", json={"workflow": wf})
        assert saved.status_code == 200
        rule_id = saved.json()["id"]
        rev1 = client.get("/desktop/revision").json()["revision"]
        assert rev1 > rev0

        # 4. Run task in Task Center (no browser!) & verify Data Center
        run_resp = client.post("/desktop/tasks/run", json={"ruleId": rule_id, "inputs": {}})
        assert run_resp.status_code == 202
        run_id = run_resp.json()["runId"]
        finished = _wait_task_done(client, run_id)
        assert finished["status"] == "completed", finished.get("errorMessage")
        assert finished["runtimeId"] == "rt_none"

        records = client.get("/desktop/data/records", params={"ruleId": rule_id}).json()
        assert records["total"] == 2
        rec_id = records["records"][0]["id"]
        single = client.get(f"/desktop/data/records/{rec_id}")
        assert single.status_code == 200
        assert single.json()["record"]["datasetName"] == "backend_quotes"

        # Export JSON & CSV & XLSX
        for fmt in ("json", "jsonl", "csv", "xlsx"):
            exp = client.post("/desktop/data/records/export", json={"ruleId": rule_id, "format": fmt})
            assert exp.status_code == 200
            assert len(exp.content) > 0

        # 5. Schedules preview + CRUD
        prev = client.post("/desktop/schedules/preview", json={"mode": "cron", "config": {"expression": "30 15 * * 1-5"}, "count": 3})
        assert prev.status_code == 200
        assert len(prev.json()["nextRuns"]) == 3

        sched = client.post("/desktop/schedules", json={
            "name": "Daily Sync",
            "ruleId": rule_id,
            "mode": "cron",
            "config": {"expression": "30 15 * * 1-5"},
            "enabled": True,
        })
        assert sched.status_code == 201
        sched_id = sched.json()["id"]

        toggled = client.patch(f"/desktop/schedules/{sched_id}/enabled", json={"enabled": False})
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] is False

        assert client.delete(f"/desktop/schedules/{sched_id}").status_code == 200
        assert client.post("/desktop/data/records/delete", json={"ruleId": rule_id, "deleteCache": True}).status_code == 200
        assert client.get("/desktop/data/records", params={"ruleId": rule_id}).json()["total"] == 0
        assert client.delete(f"/desktop/rules/{rule_id}").status_code == 200


@pytest.mark.asyncio
async def test_change_broadcaster_emits_monotonic_events():
    from backend.events import ChangeBroadcaster

    broadcaster = ChangeBroadcaster()
    assert broadcaster.revision == 0

    received = []
    gen = broadcaster.subscribe()

    async def _consumer() -> None:
        async for chunk in gen:
            received.append(chunk)
            if len(received) >= 3:
                break

    import asyncio
    task = asyncio.create_task(_consumer())
    await asyncio.sleep(0.05)
    broadcaster.publish("rules", action="saved", entity_id="wf_1")
    broadcaster.publish("data", action="emitted", meta={"count": 5})
    await asyncio.wait_for(task, timeout=2.0)
    await gen.aclose()

    assert broadcaster.revision == 2
    assert any(c["event"] == "hello" for c in received)
    assert any(c["event"] == "change" and '"topic": "rules"' in c["data"] for c in received)
    assert any(c["event"] == "change" and '"topic": "data"' in c["data"] for c in received)


def test_workflow_optimistic_concurrency_409_and_schedule_idempotency_key(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        wf = {
            "version": "1.0",
            "id": "wf_occ_test",
            "name": "OCC Flow v1",
            "settings": {"browserMode": "none"},
            "nodes": [
                {"id": "start", "slug": "start", "type": "flow.start", "label": "Start", "position": {"x": 80, "y": 160}, "config": {"browserMode": "none"}},
            ],
            "edges": [],
        }
        r1 = client.post("/desktop/rules", json={"workflow": wf})
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["version"] == 1

        # Matching expectedVersion=1 succeeds and increments version -> 2
        wf_v2 = {**wf, "name": "OCC Flow v2"}
        r2 = client.put("/desktop/rules/wf_occ_test", json={"workflow": wf_v2, "expectedVersion": 1})
        assert r2.status_code == 200
        assert r2.json()["version"] == 2
        assert r2.json()["name"] == "OCC Flow v2"

        # Stale expectedVersion=1 MUST fail with HTTP 409 Conflict + currentVersion/expectedVersion
        wf_stale = {**wf, "name": "Stale Overwrite"}
        r_conflict = client.put("/desktop/rules/wf_occ_test", json={"workflow": wf_stale, "expectedVersion": 1})
        assert r_conflict.status_code == 409
        conflict_json = r_conflict.json()
        assert conflict_json["currentVersion"] == 2
        assert conflict_json["expectedVersion"] == 1
        assert "detail" in conflict_json

        # Stored workflow remained at v2
        fetched = client.get("/desktop/rules/wf_occ_test").json()
        assert fetched["version"] == 2
        assert fetched["name"] == "OCC Flow v2"

        # Schedule create with idempotencyKey deduplicates cleanly
        sched_payload = {
            "name": "Idempotent Daily Schedule",
            "ruleId": "wf_occ_test",
            "mode": "cron",
            "config": {"expression": "0 9 * * *"},
            "enabled": True,
            "idempotencyKey": "idem-sched-wf-occ-daily",
        }
        s1 = client.post("/desktop/schedules", json=sched_payload)
        assert s1.status_code == 201
        s1_json = s1.json()
        assert s1_json["deduplicated"] is False
        assert s1_json["idempotencyKey"] == "idem-sched-wf-occ-daily"

        # Retry with same idempotencyKey returns existing schedule, deduplicated=True, 0 duplicates
        s2 = client.post("/desktop/schedules", json={**sched_payload, "name": "Different Retry Title"})
        assert s2.status_code in (200, 201)
        s2_json = s2.json()
        assert s2_json["deduplicated"] is True
        assert s2_json["id"] == s1_json["id"]
        assert len(client.get("/desktop/schedules").json()["schedules"]) == 1


def test_legacy_sqlite_schema_migration_adds_version_idempotency_and_business_key(tmp_path: Path):
    import sqlite3
    from backend.store import DesktopStore

    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "desktop.db"
    # Create legacy tables without rules.version, scheduled_jobs.idempotency_key, emitted_records.business_key
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE rules (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                target_domain TEXT NOT NULL, runtime_id TEXT NOT NULL, node_count INTEGER NOT NULL,
                last_run_id TEXT, last_run_status TEXT NOT NULL DEFAULT 'idle',
                last_run_rows INTEGER NOT NULL DEFAULT 0, last_run_at TEXT,
                workflow_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE scheduled_jobs (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, rule_id TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
                mode TEXT NOT NULL, config_json TEXT NOT NULL, summary_text TEXT NOT NULL DEFAULT '',
                timezone TEXT NOT NULL DEFAULT 'local', runtime_id TEXT, inputs_json TEXT NOT NULL,
                headless INTEGER, overlap_policy TEXT NOT NULL DEFAULT 'skip',
                misfire_policy TEXT NOT NULL DEFAULT 'skip', misfire_grace_sec INTEGER NOT NULL DEFAULT 1800,
                next_run_at TEXT, last_triggered_at TEXT, last_trigger_status TEXT,
                last_run_id TEXT, last_error TEXT, run_count INTEGER NOT NULL DEFAULT 0,
                skip_count INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE emitted_records (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, rule_id TEXT NOT NULL,
                rule_name TEXT NOT NULL, schedule_id TEXT, trigger_source TEXT NOT NULL DEFAULT 'manual',
                node_id TEXT NOT NULL, dataset_name TEXT NOT NULL, record_index INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL, preview_text TEXT NOT NULL DEFAULT '',
                deliveries_json TEXT NOT NULL, has_delivery_error INTEGER NOT NULL DEFAULT 0,
                emitted_at TEXT NOT NULL
            );
            """
        )

    store = DesktopStore(data_dir)
    with sqlite3.connect(db_path) as conn:
        rule_cols = {r[1] for r in conn.execute("PRAGMA table_info(rules)").fetchall()}
        sch_cols = {r[1] for r in conn.execute("PRAGMA table_info(scheduled_jobs)").fetchall()}
        rec_cols = {r[1] for r in conn.execute("PRAGMA table_info(emitted_records)").fetchall()}
        assert "version" in rule_cols
        assert "idempotency_key" in sch_cols
        assert "business_key" in rec_cols
        assert "cache_refs_json" in rec_cols

    # Verify idempotent upsert works on migrated DB
    res1 = store.record_emitted_items(
        run_id="r1", rule_id="rule_1", rule_name="R1", node_id="emit",
        dataset_name="ds", items=[{"record_key": "k1", "v": 1}], dedupe_key="record_key",
    )
    res2 = store.record_emitted_items(
        run_id="r2", rule_id="rule_1", rule_name="R1", node_id="emit",
        dataset_name="ds", items=[{"record_key": "k1", "v": 2}], dedupe_key="record_key",
    )
    assert res1["insertedCount"] == 1
    assert res2["insertedCount"] == 0 and res2["dedupedCount"] == 1
    assert res1["recordIds"] == res2["recordIds"]


def test_plugin_info_and_zip_download(tmp_path: Path):
    import io
    import json
    import zipfile

    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as client:
        attach_csrf(client)
        info = client.get("/desktop/plugins/info")
        assert info.status_code == 200
        info_json = info.json()
        assert info_json["mcpPath"] == "/mcp"
        assert info_json["plugins"]["claude"]["available"] is True
        assert info_json["plugins"]["codex"]["available"] is True

        for target in ("claude", "codex"):
            resp = client.get(
                f"/desktop/plugins/download/{target}",
                params={"url": "https://product-hub.xtmzb127896.space/"},
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "application/zip"
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                names = set(zf.namelist())
                assert f"product-hub/plugins/{target}/.mcp.json" in names
                assert "product-hub/INSTALL.md" in names
                # Lightweight official plugin zip does not bundle server Python code
                assert "product-hub/pyproject.toml" not in names
                mcp_cfg = json.loads(zf.read(f"product-hub/plugins/{target}/.mcp.json").decode("utf-8"))
                srv = mcp_cfg["mcpServers"]["product-hub"]
                assert srv["type"] == "http"
                if target == "codex":
                    assert srv["url"] == "https://product-hub.xtmzb127896.space/mcp"
                    assert "product-hub/.agents/plugins/marketplace.json" in names
                else:
                    assert srv["url"] == "${user_config.product_hub_url}/mcp"
                    assert "product-hub/.claude-plugin/marketplace.json" in names
                    manifest = json.loads(
                        zf.read("product-hub/plugins/claude/.claude-plugin/plugin.json").decode("utf-8")
                    )
                    assert manifest["userConfig"]["product_hub_url"]["default"] == "https://product-hub.xtmzb127896.space"

        bad_url = client.get("/desktop/plugins/download/codex", params={"url": "javascript:alert(1)"})
        assert bad_url.status_code == 400
        bad_target = client.get("/desktop/plugins/download/unknown")
        assert bad_target.status_code == 404


def test_streamable_http_mcp_endpoint_handshake_and_tools(tmp_path: Path):
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app) as client:
        attach_csrf(client)
        # POST /mcp (without trailing slash) must NOT redirect 307
        init_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-http-mcp", "version": "1.0"},
                },
            },
            follow_redirects=False,
        )
        assert init_resp.status_code == 200, init_resp.text
        init_body = init_resp.json()
        assert init_body["result"]["serverInfo"]["name"] == "product-hub"

        list_resp = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        assert list_resp.status_code == 200, list_resp.text
        tools = list_resp.json()["result"]["tools"]
        tool_names = {t["name"] for t in tools}
        assert len(tools) == 40
        assert "list_capabilities" in tool_names
        assert "recon_browser_page" in tool_names
        assert "inspect_browser_dom" in tool_names
        assert "create_code_flow" in tool_names
        assert "list_node_specs" not in tool_names
        assert "upsert_nodes" not in tool_names
        assert not any(t["name"].startswith("pi_") for t in tools)

        call_resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_workflows", "arguments": {}},
            },
            follow_redirects=False,
        )
        assert call_resp.status_code == 200, call_resp.text
        call_result = call_resp.json()["result"]
        assert not call_result.get("isError")
        assert "rules" in (call_result.get("structuredContent") or {})
