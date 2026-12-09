"""End-to-end tests for all 7 MCP tool categories and the stdio launcher."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from typing import Any

from fastapi.testclient import TestClient
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))

from backend.server import create_desktop_app
from product_hub_mcp.client import ProductHubClient
from product_hub_mcp.server import create_mcp_server


class _TestClientTransport(httpx.AsyncBaseTransport):
    """Bridges async ProductHubClient calls to a live Starlette TestClient (with lifespan)."""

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


@pytest.fixture()
def mock_data_api():
    state = {
        "rows": [
            {"id": "r1", "date": "2026-12-01", "price": 10.5},
            {"id": "r2", "date": "2026-12-02", "price": 11.2},
        ]
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"ok": True, "items": list(state["rows"])}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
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
        yield f"http://127.0.0.1:{port}/items", state
    finally:
        server.shutdown()
        server.server_close()


async def _call(mcp: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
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


@pytest.mark.asyncio
async def test_mcp_all_tool_categories(tmp_path: Path, mock_data_api):
    api_url, state = mock_data_api
    app = create_desktop_app(data_dir=tmp_path / "data", dist_dir=REPO_ROOT / "dist-web")
    with TestClient(app) as tc:
        client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
        mcp = create_mcp_server(client=client)

        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        assert len(tool_names) == 54
        for required in (
            "probe_http_api",
            "list_node_specs",
            "describe_node",
            "list_recipes",
            "get_recipe",
            "list_runtimes",
            "list_proxies",
            "list_output_targets",
            "create_workflow",
            "upsert_nodes",
            "dry_run_workflow",
            "inspect_step",
            "review_output",
            "run_workflow_task",
            "list_tasks",
            "get_task",
            "preview_schedule",
            "create_schedule",
            "toggle_schedule",
            "delete_schedule",
            "query_data_records",
            "get_data_record",
            "export_data_records",
            "delete_data_records",
            "pi_list_profiles",
            "pi_create_profile",
            "pi_upsert_attribute",
            "pi_delete_attribute",
            "pi_run_single",
            "pi_list_groups",
            "pi_merge_groups",
            "pi_approve_group",
            "pi_list_discoveries",
            "pi_adopt_discovery",
            "pi_ignore_discovery",
            "pi_run_dataset_batch",
            "pi_get_model_settings",
            "pi_update_model_settings",
        ):
            assert required in tool_names

        # 1. Discovery & Catalog
        probe = await _call(mcp, "probe_http_api", {"url": api_url})
        assert probe["ok"] is True
        assert any(a["path"] == "items" and a["length"] == 2 for a in probe["detectedListPaths"])

        specs = await _call(mcp, "list_node_specs", {"includeBrowserNodes": False})
        assert specs["count"] >= 5
        assert all(not n["requiresPage"] for n in specs["nodes"])

        desc = await _call(mcp, "describe_node", {"nodeType": "io.cache"})
        assert desc["found"] is True

        recipes = await _call(mcp, "list_recipes")
        assert any(r["pattern"] == "api_incremental_sync" for r in recipes["recipes"])
        rec = await _call(mcp, "get_recipe", {"pattern": "api_incremental_sync"})
        assert rec["found"] is True

        runtimes = await _call(mcp, "list_runtimes")
        assert runtimes["nonBrowserRuntime"]["id"] == "rt_none"
        assert "proxies" in await _call(mcp, "list_proxies")
        assert (await _call(mcp, "list_output_targets"))["builtInTarget"]["id"] == "local_db"

        # 2. Workflow Management (create + upsert_nodes + remove_node)
        created = await _call(mcp, "create_workflow", {
            "name": "MCP Full+Inc Flow",
            "description": "Test flow built via MCP",
            "browserMode": "none",
            "inputs": [{"name": "syncMode", "type": "string", "default": "full"}],
        })
        assert created["ok"] is True
        rule_id = created["rule"]["id"]

        upserted = await _call(mcp, "upsert_nodes", {
            "ruleId": rule_id,
            "nodes": [
                {
                    "id": "fetch_api",
                    "type": "net.http_request",
                    "label": "Fetch Items",
                    "connectFromId": "start",
                    "config": {"method": "GET", "url": api_url, "inheritBrowserSession": False},
                },
                {
                    "id": "dedup",
                    "type": "io.cache",
                    "label": "Dedup Items",
                    "connectFromId": "fetch_api",
                    "config": {
                        "operation": "filterNew",
                        "namespace": "mcp_test_items",
                        "items": {"$kind": "ref", "path": "fetch_api.json.items"},
                        "itemKeyExpr": "id",
                        "writeMode": "markImmediately",
                        "ttlSeconds": "0",
                    },
                },
                {
                    "id": "emit",
                    "type": "output.emit",
                    "label": "Emit Items",
                    "connectFromId": "dedup",
                    "config": {
                        "source": {"$kind": "ref", "path": "dedup.freshItems"},
                        "datasetName": "mcp_items",
                        "outputTargets": ["local_db"],
                        "dedupeKey": "id",
                    },
                },
                {
                    "id": "temp_node",
                    "type": "data.transform",
                    "label": "Temp",
                    "connectFromId": "emit",
                    "config": {"operation": "setState", "stateKey": "items", "inputValue": []},
                },
            ],
        })
        assert upserted["ok"] is True
        assert upserted["requiresBrowser"] is False

        removed = await _call(mcp, "remove_node", {"ruleId": rule_id, "nodeId": "temp_node"})
        assert removed["ok"] is True
        assert removed["topology"]["nodeCount"] == 4

        # 3. Dry-Run, Inspect Step & Review Output
        dry = await _call(mcp, "dry_run_workflow", {"ruleId": rule_id, "inputs": {"syncMode": "full"}})
        assert dry["ok"] is True
        assert dry["datasets"]["mcp_items"]["count"] == 2

        step = await _call(mcp, "inspect_step", {"runId": dry["runId"], "nodeIdOrSlug": "fetch_api"})
        assert step["found"] is True

        review = await _call(mcp, "review_output", {
            "runId": dry["runId"],
            "decision": "accept",
            "reason": "2 valid unique rows with id, date, price",
            "checks": [
                {
                    "source": "dataset",
                    "name": "mcp_items",
                    "minRecords": 2,
                    "requiredFields": ["id", "date", "price"],
                    "uniqueBy": "id",
                }
            ],
        })
        assert review["ok"] is True

        # 4. Task Center (Full run -> Incremental 0-dup -> Incremental +1 delta)
        full_task = await _call(mcp, "run_workflow_task", {"ruleId": rule_id, "inputs": {"syncMode": "full"}})
        assert full_task["ok"] is True
        assert full_task["dataCenterRecordsForRun"]["total"] == 2

        inc_noop = await _call(mcp, "run_workflow_task", {"ruleId": rule_id, "inputs": {"syncMode": "incremental"}})
        assert inc_noop["ok"] is True
        assert inc_noop["dataCenterRecordsForRun"]["total"] == 0

        state["rows"].append({"id": "r3", "date": "2026-12-03", "price": 12.0})
        inc_delta = await _call(mcp, "run_workflow_task", {"ruleId": rule_id, "inputs": {"syncMode": "incremental"}})
        assert inc_delta["ok"] is True
        assert inc_delta["dataCenterRecordsForRun"]["total"] == 1

        tasks = await _call(mcp, "list_tasks")
        assert tasks["total"] == 3
        task_detail = await _call(mcp, "get_task", {"runId": inc_delta["runId"]})
        assert task_detail["status"] == "completed"

        # 5. Data Center query + export + delete
        queried = await _call(mcp, "query_data_records", {"ruleId": rule_id, "datasetName": "mcp_items"})
        assert queried["total"] == 3
        rec_detail = await _call(mcp, "get_data_record", {"recordId": queried["records"][0]["id"]})
        assert rec_detail["record"]["datasetName"] == "mcp_items"

        export_file = tmp_path / "exported.csv"
        exported = await _call(mcp, "export_data_records", {
            "ruleId": rule_id,
            "format": "csv",
            "outputPath": str(export_file),
        })
        assert exported["ok"] is True
        assert export_file.is_file() and export_file.stat().st_size > 0

        # 6. Scheduler
        preview = await _call(mcp, "preview_schedule", {"mode": "daily", "config": {"hour": 16, "minute": 0}, "count": 3})
        assert len(preview["nextRuns"]) == 3

        sched = await _call(mcp, "create_schedule", {
            "name": "Daily MCP Incremental",
            "ruleId": rule_id,
            "mode": "daily",
            "config": {"hour": 16, "minute": 0},
            "inputs": {"syncMode": "incremental"},
        })
        sched_id = sched["id"]
        assert len((await _call(mcp, "list_schedules"))["schedules"]) == 1
        assert (await _call(mcp, "toggle_schedule", {"scheduleId": sched_id, "enabled": False}))["enabled"] is False
        assert (await _call(mcp, "delete_schedule", {"scheduleId": sched_id}))["deleted"] == sched_id

        # 7. Cleanup
        await _call(mcp, "delete_data_records", {"ruleId": rule_id, "deleteCache": True})
        assert (await _call(mcp, "query_data_records", {"ruleId": rule_id}))["total"] == 0
        await _call(mcp, "delete_workflow", {"ruleId": rule_id})


@pytest.mark.asyncio
async def test_mcp_stdio_launcher_handshake():
    params = StdioServerParameters(command=str(REPO_ROOT / "scripts" / "run-mcp.sh"))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.server_info.name == "product-hub"
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert len(names) == 54
            assert "pi_run_single" in names
            assert "pi_adopt_discovery" in names
