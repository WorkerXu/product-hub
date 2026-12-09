"""End-to-end tests for all 7 MCP tool categories and the stdio launcher."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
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
from flow_kit.quality import OutputCheck, OutputReview, review_output as evaluate_output_review
from product_hub_mcp.client import ProductHubClient, resolve_backend_url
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
        assert upserted["version"] == 2

        removed = await _call(mcp, "remove_node", {"ruleId": rule_id, "nodeId": "temp_node"})
        assert removed["ok"] is True
        assert removed["version"] == 3
        assert removed["topology"]["nodeCount"] == 4

        # 3. Dry-Run, Inspect Step & Review Output
        dry = await _call(mcp, "dry_run_workflow", {"ruleId": rule_id, "inputs": {"syncMode": "full"}})
        assert dry["ok"] is True
        assert dry["datasets"]["mcp_items"]["count"] == 2
        assert "io.cache" in dry["dryRunIsolation"]["isolatedSinks"]
        assert dry["unverifiedSideEffectNodes"] == []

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
        rev_noop = await _call(mcp, "review_output", {
            "runId": inc_noop["runId"],
            "decision": "accept",
            "reason": "incremental no-change run verified 0 rows",
            "checks": [
                {
                    "source": "dataset",
                    "name": "mcp_items",
                    "minRecords": 0,
                    "maxRecords": 0,
                    "requiredFields": ["id"],
                }
            ],
        })
        assert rev_noop["ok"] is True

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
            "idempotencyKey": "mcp-daily-idem",
        })
        sched_id = sched["id"]
        assert sched["deduplicated"] is False
        sched_dup = await _call(mcp, "create_schedule", {
            "name": "Daily MCP Incremental Retry",
            "ruleId": rule_id,
            "mode": "daily",
            "config": {"hour": 16, "minute": 0},
            "inputs": {"syncMode": "incremental"},
            "idempotencyKey": "mcp-daily-idem",
        })
        assert sched_dup["deduplicated"] is True
        assert sched_dup["id"] == sched_id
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


@pytest.mark.asyncio
async def test_mcp_tool_annotations_across_all_54_tools():
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    assert len(tools) == 54

    by_name = {t.name: t.annotations.model_dump(by_alias=True) for t in tools}

    # Explicit checks called out in plugin review
    for name in ("dry_run_workflow", "export_data_records", "create_workflow", "create_schedule"):
        assert by_name[name]["readOnlyHint"] is False, f"{name} must not be readOnlyHint=True"
        assert by_name[name]["idempotentHint"] is False, f"{name} must not be idempotentHint=True"
        assert by_name[name]["destructiveHint"] is False

    read_only_net = {"probe_http_api", "recon_page", "inspect_dom", "inspect_api", "test_locator"}
    exec_sandboxed = {
        "dry_run_workflow", "pi_run_single", "pi_run_dataset_batch",
        "run_workflow_task", "run_schedule_now", "redeliver_data_records",
    }
    write_create = {
        "create_workflow", "create_schedule", "export_data_records",
        "pi_create_profile", "pi_adopt_discovery",
    }
    write_idempotent = {
        "save_workflow", "upsert_nodes", "update_schedule", "toggle_schedule",
        "pause_task", "resume_task", "stop_task", "pi_upsert_attribute",
        "pi_approve_group", "pi_ignore_discovery", "pi_update_model_settings",
        "pi_merge_groups",
    }
    destructive = {
        "delete_workflow", "delete_schedule", "delete_data_records",
        "remove_node", "pi_delete_attribute",
    }

    for name, ann in by_name.items():
        if name in read_only_net:
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (True, False, True, True), name
        elif name in exec_sandboxed:
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (False, False, False, True), name
        elif name in write_create:
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (False, False, False, False), name
        elif name in write_idempotent:
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (False, False, True, False), name
        elif name in destructive:
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (False, True, False, False), name
        else:
            # All remaining tools are local read-only lookups
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (True, False, True, False), name


def test_review_output_rejects_failed_run_and_supports_zero_record_checks():
    # Failed run MUST be rejected even if partial records were emitted
    failed_run = {
        "runId": "run_partial_fail",
        "status": "failed",
        "error": "downstream DB write failed",
        "datasets": {"items": [{"id": "1", "title": "partial"}]},
        "traces": [],
    }
    rev_fail = evaluate_output_review(
        OutputReview(
            runId="run_partial_fail",
            decision="accept",
            reason="checking partial rows",
            checks=[OutputCheck(source="dataset", name="items", minRecords=1, requiredFields=["id"])],
        ),
        failed_run,
        expects_data=True,
    )
    assert rev_fail["ok"] is False
    assert rev_fail["status"] == "needs_repair"

    # Completed incremental no-change run with 0 rows passes minRecords=0, maxRecords=0 cleanly
    noop_run = {
        "runId": "run_inc_noop",
        "status": "completed",
        "datasets": {"synced_records": []},
        "traces": [],
    }
    rev_noop = evaluate_output_review(
        OutputReview(
            runId="run_inc_noop",
            decision="accept",
            reason="incremental no-change verification",
            checks=[
                OutputCheck(
                    source="dataset",
                    name="synced_records",
                    minRecords=0,
                    maxRecords=0,
                    requiredFields=["id"],
                    uniqueBy="id",
                )
            ],
        ),
        noop_run,
        expects_data=True,
    )
    assert rev_noop["ok"] is True

    # Exceeding maxRecords fails review
    unexpected_rows_run = {
        "runId": "run_too_many",
        "status": "completed",
        "datasets": {"synced_records": [{"id": "dup_1"}]},
        "traces": [],
    }
    rev_over = evaluate_output_review(
        OutputReview(
            runId="run_too_many",
            decision="accept",
            reason="expected 0 rows on no-change run",
            checks=[OutputCheck(source="dataset", name="synced_records", minRecords=0, maxRecords=0, requiredFields=["id"])],
        ),
        unexpected_rows_run,
        expects_data=True,
    )
    assert rev_over["ok"] is False


def test_resolve_backend_url_precedence_and_placeholder_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_dir = tmp_path / "xdg" / "product-hub"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps({"url": "https://hub.example.test/"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    # Unresolved Claude userConfig placeholder must be ignored in favor of config.json
    monkeypatch.setenv("PRODUCT_HUB_URL", "${user_config.product_hub_url}")
    assert resolve_backend_url() == "https://hub.example.test"

    # Valid env overrides config.json
    monkeypatch.setenv("PRODUCT_HUB_URL", "http://127.0.0.1:9999/")
    assert resolve_backend_url() == "http://127.0.0.1:9999"

    # Explicit base_url overrides env
    assert resolve_backend_url("https://explicit.example.test/") == "https://explicit.example.test"


@pytest.mark.asyncio
async def test_isolated_codex_cache_dir_launch_and_tool_call(tmp_path: Path):
    """Simulate Codex copying plugins/codex into an isolated cache dir outside the repo."""
    # Start a lightweight HTTP mock backend on an ephemeral localhost port
    hits: list[str] = []

    class MockHubHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            hits.append(self.path)
            if self.path == "/desktop/rules":
                body = json.dumps({"rules": [{"id": "rule_from_isolated_mock", "name": "Isolated Mock Rule", "version": 1}]}).encode("utf-8")
            elif self.path == "/desktop/runtimes":
                body = json.dumps({"runtimes": []}).encode("utf-8")
            else:
                body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHubHandler)
    mock_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # Copy plugins/codex into an isolated cache path (../.. cannot find repo!)
        isolated_plugin = tmp_path / "codex_cache" / "product-hub-local" / "product-hub" / "0.1.0"
        shutil.copytree(REPO_ROOT / "plugins" / "codex", isolated_plugin)
        launcher = isolated_plugin / "scripts" / "launch-mcp.sh"
        assert launcher.is_file()

        # Write XDG config.json with repo root + mock backend URL
        xdg_dir = tmp_path / "xdg_config"
        cfg_dir = xdg_dir / "product-hub"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.json").write_text(
            json.dumps({"root": str(REPO_ROOT), "url": mock_url}),
            encoding="utf-8",
        )

        # Build clean env: unset PRODUCT_HUB_ROOT, pass unresolved placeholder for PRODUCT_HUB_URL
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(xdg_dir),
            "PRODUCT_HUB_URL": "${user_config.product_hub_url}",
        }
        (tmp_path / "home").mkdir(exist_ok=True)

        params = StdioServerParameters(command=str(launcher), env=env, cwd=str(isolated_plugin))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.server_info.name == "product-hub"
                tools = await session.list_tools()
                assert len(tools.tools) == 54

                # Execute a real read-only tool call and prove it hit mock_url from config.json
                res = await session.call_tool("list_workflows", {})
                if getattr(res, "structuredContent", None):
                    payload = res.structuredContent
                else:
                    payload = json.loads(res.content[0].text)
                assert payload["rules"][0]["id"] == "rule_from_isolated_mock"
                assert "/desktop/rules" in hits
    finally:
        server.shutdown()
        server.server_close()
