"""Integration tests for the standalone Product Hub FastAPI backend."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any

from fastapi.testclient import TestClient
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
