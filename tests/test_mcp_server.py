"""End-to-end tests for the 40-tool Code-First MCP server and stdio launcher."""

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

from csrf_test_helpers import csrf_headers

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp-server"))

from backend.server import create_desktop_app
from flow_kit.quality import OutputCheck, OutputReview, review_output as evaluate_output_review
from product_hub_mcp.client import ProductHubClient, resolve_backend_url
from product_hub_mcp.server import create_mcp_server


RETIRED_LEGACY_TOOLS = frozenset({
    "list_node_specs",
    "describe_node",
    "list_recipes",
    "get_recipe",
    "create_workflow",
    "save_workflow",
    "upsert_nodes",
    "remove_node",
    "dry_run_workflow",
    "recon_page",
    "inspect_dom",
    "inspect_api",
    "test_locator",
    "pause_task",
    "resume_task",
})

EXPECTED_CODE_FIRST_TOOLS = frozenset({
    # 1. Discovery & Capabilities (7)
    "probe_http_api",
    "recon_browser_page",
    "inspect_browser_dom",
    "list_capabilities",
    "list_runtimes",
    "list_proxies",
    "list_output_targets",
    # 2. Shared Modules & Encrypted Secret Profiles (7)
    "list_shared_modules",
    "get_shared_module",
    "save_shared_module",
    "delete_shared_module",
    "list_secret_profiles",
    "save_secret_profile",
    "delete_secret_profile",
    # 3. Code Flows & Snapshots (8)
    "list_workflows",
    "get_workflow",
    "create_code_flow",
    "update_code_flow",
    "dry_run_code_flow",
    "list_flow_snapshots",
    "rollback_flow_snapshot",
    "delete_workflow",
    # 4. Dry-Run & Stage Verification (2)
    "inspect_step",
    "review_output",
    # 5. Task Center (4)
    "run_workflow_task",
    "list_tasks",
    "get_task",
    "stop_task",
    # 6. Scheduler (7)
    "preview_schedule",
    "list_schedules",
    "create_schedule",
    "update_schedule",
    "toggle_schedule",
    "run_schedule_now",
    "delete_schedule",
    # 7. Data Center (5)
    "query_data_records",
    "get_data_record",
    "export_data_records",
    "delete_data_records",
    "redeliver_data_records",
})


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
        mcp = create_mcp_server(client=client, export_dir=tmp_path / "data" / "exports")

        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        assert len(tool_names) == 40
        assert tool_names == EXPECTED_CODE_FIRST_TOOLS
        assert tool_names.isdisjoint(RETIRED_LEGACY_TOOLS)
        assert not any(name.startswith("pi_") for name in tool_names)

        # 1. Discovery & Capabilities (including masked secret/capability checks)
        probe = await _call(mcp, "probe_http_api", {"url": api_url})
        assert probe["ok"] is True
        assert any(a["path"] == "items" and a["length"] == 2 for a in probe["detectedListPaths"])

        secret_raw = "mcp-super-secret-value-9988"
        saved_sec = await _call(mcp, "save_secret_profile", {
            "name": "mcp_demo_api",
            "description": "MCP test secret",
            "fields": {"apiKey": secret_raw, "tenant": "demo-tenant"},
        })
        assert saved_sec["name"] == "mcp_demo_api"
        assert secret_raw not in json.dumps(saved_sec)
        listed_sec = await _call(mcp, "list_secret_profiles")
        assert secret_raw not in json.dumps(listed_sec)
        assert any(p["name"] == "mcp_demo_api" for p in listed_sec["secrets"])

        saved_mod = await _call(mcp, "save_shared_module", {
            "name": "mcp_helper",
            "description": "MCP helper",
            "code": "def tag_item(item, prefix):\n    return {**item, 'tag': prefix}\n",
        })
        assert saved_mod["name"] == "mcp_helper"
        assert saved_mod["version"] == 1
        got_mod = await _call(mcp, "get_shared_module", {"name": "mcp_helper"})
        assert "def tag_item" in got_mod["code"]
        listed_mods = await _call(mcp, "list_shared_modules")
        assert any(m["name"] == "mcp_helper" for m in listed_mods["modules"])

        # Seed a masked capability secret in Node Manager (e.g., ai.llm) and verify list_capabilities masks it
        llm_secret_raw = "sk-live-never-leak-to-mcp-123456"
        nm_resp = tc.put(
            "/node-manager/configs/ai.llm/profiles/new",
            headers=csrf_headers(tc),
            json={
                "name": "Test LLM",
                "values": {
                    "mode": "custom",
                    "baseUrl": "https://api.example.test/v1",
                    "apiKey": llm_secret_raw,
                    "model": "gpt-4o-mini",
                },
                "isDefault": True,
                "enableAfterSave": False,
            },
        )
        assert nm_resp.status_code == 200

        caps = await _call(mcp, "list_capabilities")
        caps_dump = json.dumps(caps)
        assert secret_raw not in caps_dump
        assert llm_secret_raw not in caps_dump
        for cap_key in ("ai.llm", "doc.ocr", "io.database", "io.file", "io.cache", "net.notify"):
            assert cap_key in caps["capabilities"], f"Missing capability {cap_key}"
        assert caps["capabilities"]["ai.llm"]["profiles"][0]["name"] == "Test LLM"
        assert "apiKey" in caps["capabilities"]["ai.llm"]["profiles"][0]["maskedSecrets"]
        assert "apiKey" not in caps["capabilities"]["ai.llm"]["profiles"][0]["config"]
        assert any(p["name"] == "mcp_demo_api" for p in caps["secretProfiles"])
        assert any(m["name"] == "mcp_helper" for m in caps["sharedModules"])
        assert caps["runtimes"]["nonBrowserRuntime"]["id"] == "rt_none"
        assert caps["outputTargets"]["builtInTarget"]["id"] == "local_db"

        runtimes = await _call(mcp, "list_runtimes")
        assert runtimes["nonBrowserRuntime"]["id"] == "rt_none"
        assert "proxies" in await _call(mcp, "list_proxies")
        assert (await _call(mcp, "list_output_targets"))["builtInTarget"]["id"] == "local_db"

        # 2. Code Flow Creation + Dry-Run + Stage Inspection + Quality Review
        cf_code_v1 = (
            "from shared.mcp_helper import tag_item\n"
            "def run(ctx):\n"
            "    mode = ctx.inputs.get('syncMode') or 'full'\n"
            "    sec = ctx.secrets.get('mcp_demo_api')\n"
            "    with ctx.stage('fetch', '拉取数据') as st:\n"
            "        ctx.log('using secret ' + sec['apiKey'])\n"
            f"        resp = ctx.http.get({api_url!r})\n"
            "        raw_items = resp.json().get('items', [])\n"
            "        rows = [tag_item(r, 'v1') for r in raw_items]\n"
            "        res = ctx.emit('mcp_cf_items', rows, business_key='id', mode=mode)\n"
            "        st.metric('inserted', res['inserted'])\n"
            "    return {'v': 1, 'mode': mode, 'inserted': res['inserted']}\n"
        )
        cf_created = await _call(mcp, "create_code_flow", {
            "name": "MCP Full+Inc Code Flow",
            "description": "End-to-end Code Flow built via MCP",
            "entryCode": cf_code_v1,
            "inputs": [{"name": "syncMode", "type": "string", "default": "full", "options": ["full", "incremental"]}],
            "outputs": [{"datasetName": "mcp_cf_items", "businessKeyField": "id"}],
            "requiredSecrets": ["mcp_demo_api"],
            "sharedModules": ["mcp_helper"],
        })
        assert cf_created["ok"] is True
        assert cf_created["flowKind"] == "code"
        rule_id = cf_created["rule"]["id"]

        listed_wf = await _call(mcp, "list_workflows")
        assert any(r["id"] == rule_id and r["flowKind"] == "code" for r in listed_wf["rules"])
        got_wf = await _call(mcp, "get_workflow", {"ruleId": rule_id})
        assert got_wf["id"] == rule_id

        cf_dry = await _call(mcp, "dry_run_code_flow", {"ruleId": rule_id, "inputs": {"syncMode": "full"}})
        assert cf_dry["ok"] is True
        assert cf_dry["datasets"]["mcp_cf_items"]["count"] == 2
        assert secret_raw not in json.dumps(cf_dry)

        cf_step = await _call(mcp, "inspect_step", {"runId": cf_dry["runId"], "nodeIdOrSlug": "fetch"})
        assert cf_step["found"] is True
        assert secret_raw not in json.dumps(cf_step)

        review = await _call(mcp, "review_output", {
            "runId": cf_dry["runId"],
            "decision": "accept",
            "reason": "2 valid unique rows with id, date, price, tag",
            "checks": [
                {
                    "source": "dataset",
                    "name": "mcp_cf_items",
                    "minRecords": 2,
                    "requiredFields": ["id", "date", "price", "tag"],
                    "uniqueBy": "id",
                }
            ],
        })
        assert review["ok"] is True

        # 3. Update + Immutable Snapshots + Rollback
        cf_code_v2 = cf_code_v1.replace("'v1'", "'v2'").replace("'v': 1", "'v': 2")
        cf_updated = await _call(mcp, "update_code_flow", {"ruleId": rule_id, "entryCode": cf_code_v2})
        assert cf_updated["ok"] is True
        assert cf_updated["rule"]["version"] == 2

        snaps = await _call(mcp, "list_flow_snapshots", {"ruleId": rule_id})
        assert len(snaps["snapshots"]) >= 2

        rolled = await _call(mcp, "rollback_flow_snapshot", {"ruleId": rule_id, "version": 1})
        assert rolled["ok"] is True
        assert "'v1'" in rolled["rule"]["workflow"]["entryCode"]

        # 4. Task Center (Full run -> Incremental 0-dup -> Incremental +1 delta)
        full_task = await _call(mcp, "run_workflow_task", {"ruleId": rule_id, "inputs": {"syncMode": "full"}})
        assert full_task["ok"] is True
        assert full_task["flowKind"] == "code"
        assert full_task["dataCenterRecordsForRun"]["total"] == 2
        assert len(full_task["stages"]) == 1
        assert secret_raw not in json.dumps(full_task)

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
                    "name": "mcp_cf_items",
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
        assert task_detail["flowKind"] == "code"
        assert len(task_detail["stages"]) == 1

        # 5. Data Center query + export + delete
        queried = await _call(mcp, "query_data_records", {"ruleId": rule_id, "datasetName": "mcp_cf_items"})
        assert queried["total"] == 3
        rec_detail = await _call(mcp, "get_data_record", {"recordId": queried["records"][0]["id"]})
        assert rec_detail["record"]["datasetName"] == "mcp_cf_items"

        export_file = tmp_path / "data" / "exports" / "exported.csv"
        exported = await _call(mcp, "export_data_records", {
            "ruleId": rule_id,
            "format": "csv",
            "outputPath": "exported.csv",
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
        await _call(mcp, "delete_shared_module", {"name": "mcp_helper"})
        await _call(mcp, "delete_secret_profile", {"nameOrId": "mcp_demo_api"})


@pytest.mark.asyncio
async def test_mcp_stdio_launcher_handshake():
    params = StdioServerParameters(command=str(REPO_ROOT / "scripts" / "run-mcp.sh"))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.server_info.name == "product-hub"
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert len(names) == 40
            assert names == EXPECTED_CODE_FIRST_TOOLS
            assert names.isdisjoint(RETIRED_LEGACY_TOOLS)
            assert not any(n.startswith("pi_") for n in names)


@pytest.mark.asyncio
async def test_mcp_tool_annotations_across_all_40_tools():
    mcp = create_mcp_server()
    tools = await mcp.list_tools()
    assert len(tools) == 40
    tool_names = {t.name for t in tools}
    assert tool_names == EXPECTED_CODE_FIRST_TOOLS
    assert tool_names.isdisjoint(RETIRED_LEGACY_TOOLS)
    assert not any(t.name.startswith("pi_") for t in tools)

    by_name = {t.name: t.annotations.model_dump(by_alias=True) for t in tools}

    for name in ("dry_run_code_flow", "export_data_records", "create_code_flow", "create_schedule"):
        assert by_name[name]["readOnlyHint"] is False, f"{name} must not be readOnlyHint=True"
        assert by_name[name]["idempotentHint"] is False, f"{name} must not be idempotentHint=True"
        assert by_name[name]["destructiveHint"] is False

    read_only_net = {"probe_http_api", "recon_browser_page", "inspect_browser_dom"}
    exec_sandboxed = {
        "dry_run_code_flow",
        "run_workflow_task", "run_schedule_now", "redeliver_data_records",
    }
    write_create = {
        "create_code_flow", "create_schedule", "export_data_records",
    }
    write_idempotent = {
        "update_code_flow", "rollback_flow_snapshot",
        "save_shared_module", "save_secret_profile",
        "update_schedule", "toggle_schedule",
        "stop_task",
    }
    destructive = {
        "delete_workflow", "delete_schedule", "delete_data_records",
        "delete_shared_module", "delete_secret_profile",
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
            # All remaining tools are local read-only lookups (including list_capabilities)
            assert (ann["readOnlyHint"], ann["destructiveHint"], ann["idempotentHint"], ann["openWorldHint"]) == (True, False, True, False), name


def test_review_output_rejects_failed_run_and_supports_zero_record_checks():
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

    monkeypatch.setenv("PRODUCT_HUB_URL", "${user_config.product_hub_url}")
    assert resolve_backend_url() == "https://hub.example.test"

    monkeypatch.setenv("PRODUCT_HUB_URL", "http://127.0.0.1:9999/")
    assert resolve_backend_url() == "http://127.0.0.1:9999"

    assert resolve_backend_url("https://explicit.example.test/") == "https://explicit.example.test"


@pytest.mark.asyncio
async def test_isolated_codex_cache_dir_launch_and_tool_call(tmp_path: Path):
    """Simulate Codex copying plugins/codex into an isolated cache dir outside the repo."""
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
        isolated_plugin = tmp_path / "codex_cache" / "product-hub-local" / "product-hub" / "0.1.0"
        shutil.copytree(REPO_ROOT / "plugins" / "codex", isolated_plugin)
        launcher = isolated_plugin / "scripts" / "launch-mcp.sh"
        assert launcher.is_file()

        xdg_dir = tmp_path / "xdg_config"
        cfg_dir = xdg_dir / "product-hub"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.json").write_text(
            json.dumps({"root": str(REPO_ROOT), "url": mock_url}),
            encoding="utf-8",
        )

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
                names = {t.name for t in tools.tools}
                assert len(names) == 40
                assert names == EXPECTED_CODE_FIRST_TOOLS
                assert names.isdisjoint(RETIRED_LEGACY_TOOLS)
                assert not any(n.startswith("pi_") for n in names)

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


@pytest.mark.asyncio
async def test_review_output_checks_ergonomics_and_preview_schedule_edge_cases(tmp_path: Path):
    """Verify review_output check aliases/inference and preview_schedule multi-branch cron, window_interval, and ToolError surfacing."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    app = create_desktop_app(data_dir=tmp_path / "hub_review_sched", dist_dir=tmp_path / "dist")
    with TestClient(app) as tc:
        hub_client = ProductHubClient(base_url="http://testserver", transport=_TestClientTransport(tc))
        mcp = create_mcp_server(client=hub_client, export_dir=tmp_path / "hub_review_sched" / "exports")

        # 1. review_output schema explicitly exposes ReviewCheckInput properties
        tools = {t.name: t for t in await mcp.list_tools()}
        review_schema_str = json.dumps(tools["review_output"].input_schema)
        assert "source" in review_schema_str
        assert "name" in review_schema_str
        assert "minRecords" in review_schema_str

        # Create a 1-dataset code flow and dry-run it
        single_flow = await _call(mcp, "create_code_flow", {
            "name": "Single DS Flow",
            "entryCode": (
                "def run(ctx):\n"
                "    with ctx.stage('emit'):\n"
                "        ctx.emit('items_one', [{'record_key': 'k1', 'title': 'A'}, {'record_key': 'k2', 'title': 'B'}], business_key='record_key')\n"
                "    return {'ok': True}\n"
            ),
            "outputs": [{"datasetName": "items_one", "businessKey": "record_key"}],
        })
        dry1 = await _call(mcp, "dry_run_code_flow", {"ruleId": single_flow["rule"]["id"]})
        assert dry1["ok"] is True

        # Case A: datasetName alias without source/name
        rev_alias = await _call(mcp, "review_output", {
            "runId": dry1["runId"],
            "decision": "accept",
            "reason": "datasetName alias accepted",
            "checks": [{"datasetName": "items_one", "minRecords": 2, "requiredFields": ["record_key", "title"], "uniqueBy": "record_key"}],
        })
        assert rev_alias["ok"] is True

        # Case B: omit both source & name on single-dataset run -> auto-inferred
        rev_inferred = await _call(mcp, "review_output", {
            "runId": dry1["runId"],
            "decision": "accept",
            "reason": "single dataset auto-inferred",
            "checks": [{"minRecords": 1, "maxRecords": 5, "uniqueBy": "record_key"}],
        })
        assert rev_inferred["ok"] is True
        assert rev_inferred["checkedSources"][0]["name"] == "items_one"

        # Case C: multi-dataset run omitting name -> actionable ToolError (NOT UnexpectedToolError!)
        multi_flow = await _call(mcp, "create_code_flow", {
            "name": "Multi DS Flow",
            "entryCode": (
                "def run(ctx):\n"
                "    with ctx.stage('emit'):\n"
                "        ctx.emit('ds_a', [{'id': '1'}], business_key='id')\n"
                "        ctx.emit('ds_b', [{'id': '2'}], business_key='id')\n"
                "    return {'ok': True}\n"
            ),
            "outputs": [{"datasetName": "ds_a", "businessKey": "id"}, {"datasetName": "ds_b", "businessKey": "id"}],
        })
        dry2 = await _call(mcp, "dry_run_code_flow", {"ruleId": multi_flow["rule"]["id"]})
        assert dry2["ok"] is True
        with pytest.raises(ToolError) as exc_multi:
            await _call(mcp, "review_output", {
                "runId": dry2["runId"],
                "decision": "accept",
                "reason": "ambiguous check without dataset name",
                "checks": [{"minRecords": 1, "uniqueBy": "id"}],
            })
        assert not isinstance(exc_multi.value, UnexpectedToolError)
        assert "ds_a" in str(exc_multi.value) and "ds_b" in str(exc_multi.value)

        # 2. preview_schedule: multi-window window_interval with count=30, start==end point, aliases, Sunday=0
        win_prev = await _call(mcp, "preview_schedule", {
            "mode": "window_interval",
            "config": {
                "every": 15,
                "unit": "minutes",
                "windows": [
                    {"start": "09:30", "end": "11:30"},
                    {"start": "13:00", "end": "15:00"},
                    {"start": "16:30", "end": "16:30"},
                ],
                "daysOfWeek": [1, 2, 3, 4, 5, 0],
            },
            "timezone": "Asia/Shanghai",
            "count": 30,
        })
        assert win_prev["ok"] is True
        assert len(win_prev["nextRuns"]) == 30

        # 3. preview_schedule: multi-branch ';' cron with count=25
        cron_prev = await _call(mcp, "preview_schedule", {
            "mode": "cron",
            "config": {"expression": "30 9 * * 1-5; 30 11 * * 1-5; 0 15 * * 1-5"},
            "timezone": "Asia/Shanghai",
            "count": 25,
        })
        assert cron_prev["ok"] is True
        assert len(cron_prev["nextRuns"]) == 25
        assert "3 段定时" in cron_prev["summary"]

        # 4. preview_schedule: invalid cron raises actionable ToolError (NOT UnexpectedToolError!)
        with pytest.raises(ToolError) as exc_cron:
            await _call(mcp, "preview_schedule", {
                "mode": "cron",
                "config": {"expression": "0 9,11:30 * * 1-5"},
                "timezone": "Asia/Shanghai",
                "count": 5,
            })
        assert not isinstance(exc_cron.value, UnexpectedToolError)
        assert "11:30" in str(exc_cron.value)
