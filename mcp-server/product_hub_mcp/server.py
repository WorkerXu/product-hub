"""Shared MCP server (Streamable HTTP + stdio) for the standalone Product Hub dataflow platform.

Exposes 8 dataflow tool categories (52 tools):
1. Discovery & Probing: probe_http_api, recon_page, inspect_dom, inspect_api, test_locator
2. Catalog & Environment: list_node_specs, describe_node, list_recipes, get_recipe,
   list_runtimes, list_proxies, list_output_targets
3. Code Flows, Shared Modules & Secret Profiles:
   list_shared_modules, get_shared_module, save_shared_module, delete_shared_module,
   list_secret_profiles, save_secret_profile, delete_secret_profile,
   create_code_flow, update_code_flow, dry_run_code_flow,
   list_flow_snapshots, rollback_flow_snapshot
4. Workflow Management: list_workflows, get_workflow, create_workflow, save_workflow,
   upsert_nodes, remove_node, delete_workflow
5. Dry-Run & Quality Verification: dry_run_workflow, inspect_step, review_output
6. Task Center: run_workflow_task, list_tasks, get_task, pause_task, resume_task, stop_task
7. Scheduler: preview_schedule, list_schedules, create_schedule, update_schedule,
   toggle_schedule, run_schedule_now, delete_schedule
8. Data Center: query_data_records, get_data_record, export_data_records,
   delete_data_records, redeliver_data_records

Product Attribute Center (属性中心) profile/attribute management, group governance, discovery
adoption, single-item debug, dataset batch runs, and WeMM model settings are managed exclusively
via the Product Hub Web console and backend REST APIs (`/desktop/product-intel/*`).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any, Literal
import uuid

# Ensure repository root is importable when launched from any working directory.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Configure logging strictly to stderr so stdout stays pure JSON-RPC stdio.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.WARNING,
    format="%(asctime)s [product-hub-mcp] %(levelname)s %(message)s",
)
logger = logging.getLogger("product_hub_mcp")

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from flow_kit.graph_builder import BatchUpsertError, CanvasGraphBuilder, ConnectionScopeError
from flow_kit.quality import OutputCheck, OutputReview, output_samples, review_output as evaluate_output_review
from flow_kit.recipes import RECIPES, get_recipe as load_recipe_blueprint
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.engine.debug import sample_value
from geefox_actuator.models.ir import FieldSchema, GFlowWorkflow, StateSlotDef
from geefox_actuator.protocol import get_node_spec_map
from product_hub_mcp.client import ProductHubApiError, ProductHubClient


_MAX_DRY_RUN_CACHE = 40
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "stopped"})

_SERVER_INSTRUCTIONS = (
    "Product Hub is a code-first, browser-optional dataflow platform. "
    "Choose the lightest tool matching user intent: for ad-hoc one-off API checks or data lookups, "
    "call probe_http_api or query_data_records directly without creating a workflow or schedule. "
    "For reusable API sync, scraping, cleaning, pagination, signing/decryption, or database/LLM/OCR pipelines, "
    "DEFAULT to first-class Code Flows (create_code_flow / update_code_flow) + Shared Modules "
    "(save_shared_module, imported via `from shared.<name> import ...`) + Encrypted Secret Profiles "
    "(save_secret_profile, accessed via `ctx.secrets.get(...)`) + Platform `ctx.*` SDK "
    "(`ctx.stage`, `ctx.emit`, `ctx.kv`, `ctx.checkpoint`, `ctx.dedupe`, `ctx.http`, `ctx.db`, `ctx.llm`, `ctx.ocr`, `ctx.file`). "
    "Reserve visual Graph Flows (create_workflow / upsert_nodes) for browser RPA, DOM extraction, or human takeover. "
    "Always verify with dry_run_code_flow (or dry_run_workflow) -> inspect_step -> review_output before running production tasks."
)


class _DryRunStore:
    """In-memory bounded LRU cache of dry-run results for inspect_step and review_output."""

    def __init__(self, max_entries: int = _MAX_DRY_RUN_CACHE) -> None:
        self._max = max_entries
        self._runs: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def put(self, run_id: str, payload: dict[str, Any]) -> None:
        self._runs[run_id] = payload
        self._runs.move_to_end(run_id)
        while len(self._runs) > self._max:
            self._runs.popitem(last=False)

    def get(self, run_id: str) -> dict[str, Any] | None:
        item = self._runs.get(run_id)
        if item is not None:
            self._runs.move_to_end(run_id)
        return item


def _summarize_trace(trace: dict[str, Any]) -> dict[str, Any]:
    if "name" in trace and "nodeType" not in trace:
        summary: dict[str, Any] = {
            "id": trace.get("id"),
            "name": trace.get("name"),
            "label": trace.get("label"),
            "status": trace.get("status"),
            "durationMs": trace.get("durationMs"),
        }
        if trace.get("error"):
            summary["error"] = trace.get("error")
        if trace.get("metrics"):
            summary["metrics"] = trace.get("metrics")
        if trace.get("datasets"):
            summary["datasets"] = trace.get("datasets")
        return summary
    out_val = trace.get("output")
    summary = {
        "nodeId": trace.get("nodeId"),
        "slug": trace.get("slug"),
        "nodeType": trace.get("nodeType"),
        "status": trace.get("status"),
        "durationMs": trace.get("durationMs"),
    }
    if trace.get("error"):
        summary["error"] = trace.get("error")
    if isinstance(out_val, dict):
        summary["outputKeys"] = list(out_val.keys())[:20]
        for key in ("status", "count", "freshCount", "cachedCount", "writtenCount", "found", "exists", "rows"):
            if key in out_val and not isinstance(out_val[key], (dict, list)):
                summary[key] = out_val[key]
        if isinstance(out_val.get("items"), list):
            summary["itemsCount"] = len(out_val["items"])
        if isinstance(out_val.get("freshItems"), list):
            summary["freshItemsCount"] = len(out_val["freshItems"])
    elif isinstance(out_val, list):
        summary["itemsCount"] = len(out_val)
    return summary


def _summarize_datasets(datasets: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name, rows in (datasets or {}).items():
        row_list = rows if isinstance(rows, list) else []
        fields: list[str] = []
        if row_list and isinstance(row_list[0], dict):
            fields = list(row_list[0].keys())[:30]
        result[name] = {
            "count": len(row_list),
            "fields": fields,
            "sample": sample_value(row_list[:3]),
        }
    return result


async def _fetch_all_node_specs(client: ProductHubClient) -> dict[str, dict[str, Any]]:
    spec_map = deepcopy(get_node_spec_map())
    try:
        remote = await client.request_json("GET", "/node-specs")
        specs = remote.get("nodes") if isinstance(remote, dict) else remote
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, dict) and spec.get("type"):
                    spec_map[str(spec["type"])] = spec
    except Exception as exc:
        logger.debug("Fallback to local protocol node specs: %s", exc)
    return spec_map


async def _ensure_browser_session(
    client: ProductHubClient,
    session_id: str | None,
    headless: bool = True,
) -> str:
    if session_id and session_id.strip():
        return session_id.strip()
    created = await client.request_json("POST", "/sessions", json_body={"headless": headless})
    sid = str(created.get("sessionId") or "")
    if not sid:
        raise RuntimeError("Failed to create browser recon session on Product Hub backend.")
    return sid


def _sync_browser_mode(workflow: GFlowWorkflow, browser_mode: str) -> None:
    workflow.settings["browserMode"] = browser_mode
    start_mode = "none" if browser_mode == "none" else ("eager" if browser_mode in ("always", "eager") else "lazy")
    for node in workflow.nodes:
        if node.type == "flow.start":
            node.config = {**(node.config or {}), "browserMode": start_mode}


def _normalize_schedule_args(mode: str, config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Normalize schedule mode/config, accepting native modes plus daily/weekly shorthands."""
    cfg = dict(config or {})
    if mode == "daily":
        hour = int(cfg.pop("hour", 9))
        minute = int(cfg.pop("minute", 0))
        cfg["expression"] = f"{minute} {hour} * * *"
        return "cron", cfg
    if mode == "weekly":
        hour = int(cfg.pop("hour", 9))
        minute = int(cfg.pop("minute", 0))
        days = cfg.pop("daysOfWeek", cfg.pop("weekdays", [1, 2, 3, 4, 5]))
        day_str = ",".join(str(0 if int(d) == 7 else int(d)) for d in days)
        cfg["expression"] = f"{minute} {hour} * * {day_str}"
        return "cron", cfg
    return mode, cfg


_READ_ONLY_LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_READ_ONLY_NET = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
_EXEC_SANDBOXED = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_WRITE_CREATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
_WRITE_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def create_mcp_server(client: ProductHubClient | None = None) -> MCPServer:
    """Create and configure the Product Hub MCPServer instance."""
    hub = client or ProductHubClient()
    dry_runs = _DryRunStore()
    mcp = MCPServer(
        name="product-hub",
        title="Product Hub Dataflow Platform",
        description="General-purpose visual dataflow automation, API probing, task execution, scheduling, and Data Center management.",
        instructions=_SERVER_INSTRUCTIONS,
        log_level="WARNING",
    )

    # =========================================================================
    # 1. Discovery & Probing
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_NET)
    async def probe_http_api(
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        body: Any = None,
        bodyType: Literal["none", "json", "form", "text"] = "none",
        timeoutSeconds: float = 20.0,
        followRedirects: bool = True,
        sampleSize: int = 5,
    ) -> dict[str, Any]:
        """Probe an HTTP/REST/JSON/JSONP/CSV endpoint without launching a browser.

        Returns HTTP status, headers, top-level structure, detected array/list paths,
        inferred field schemas, sample records, and pagination hints.
        """
        payload: dict[str, Any] = {
            "url": url,
            "method": method,
            "headers": headers or {},
            "params": params or {},
            "body": body,
            "bodyType": bodyType,
            "timeoutSeconds": timeoutSeconds,
            "followRedirects": followRedirects,
            "sampleSize": sampleSize,
        }
        return await hub.request_json("POST", "/desktop/probe/http", json_body=payload, timeout=max(30.0, timeoutSeconds + 10.0))

    @mcp.tool(annotations=_READ_ONLY_NET)
    async def recon_page(
        url: str,
        sessionId: str | None = None,
        waitUntil: Literal["domcontentloaded", "load", "networkidle"] = "domcontentloaded",
        settleMs: int = 1200,
        headless: bool = True,
        proxyMode: Literal["inherit", "default", "profile", "direct"] | None = None,
        proxyId: str | None = None,
    ) -> dict[str, Any]:
        """[Optional Browser] Open a URL in a browser session and return DOM/API recon summary."""
        sid = await _ensure_browser_session(hub, sessionId, headless=headless)
        body: dict[str, Any] = {"url": url, "waitUntil": waitUntil, "settleMs": settleMs}
        if proxyMode is not None:
            body["proxyMode"] = proxyMode
        if proxyId is not None:
            body["proxyId"] = proxyId
        report = await hub.request_json("POST", f"/sessions/{sid}/recon", json_body=body, timeout=90.0)
        if isinstance(report, dict):
            report = {k: v for k, v in report.items() if k != "screenshotBase64"}
            report["sessionId"] = sid
        return report

    @mcp.tool(annotations=_READ_ONLY_NET)
    async def inspect_dom(
        sessionId: str,
        selector: str = "body",
        maxDepth: int = 4,
        maxChildren: int = 20,
        maxNodes: int = 120,
        includeAttributes: bool = True,
        frameChain: list[str] | None = None,
    ) -> dict[str, Any]:
        """[Optional Browser] Inspect live DOM tree under a CSS selector in an active session."""
        body: dict[str, Any] = {
            "selector": selector,
            "maxDepth": maxDepth,
            "maxChildren": maxChildren,
            "maxNodes": maxNodes,
            "includeAttributes": includeAttributes,
            "frameChain": frameChain or [],
        }
        return await hub.request_json("POST", f"/sessions/{sessionId}/inspect-dom", json_body=body)

    @mcp.tool(annotations=_READ_ONLY_NET)
    async def inspect_api(
        sessionId: str,
        urlPattern: str = "",
        includeSample: bool = True,
        limit: int = 20,
    ) -> dict[str, Any]:
        """[Optional Browser] Inspect captured XHR/fetch JSON APIs from an active browser session."""
        body = {
            "urlPattern": urlPattern,
            "includeSample": includeSample,
            "limit": limit,
        }
        return await hub.request_json("POST", f"/sessions/{sessionId}/inspect-api", json_body=body)

    @mcp.tool(annotations=_READ_ONLY_NET)
    async def test_locator(
        sessionId: str,
        locator: dict[str, Any],
        captureScreenshot: bool = False,
    ) -> dict[str, Any]:
        """[Optional Browser] Test a GFlow locator object against the current page in a session."""
        res = await hub.request_json(
            "POST",
            f"/sessions/{sessionId}/test-locator",
            json_body={"locator": locator, "captureScreenshot": captureScreenshot},
        )
        if isinstance(res, dict):
            res = {k: v for k, v in res.items() if k != "screenshotBase64"}
        return res

    # =========================================================================
    # 2. Catalog & Environment
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_node_specs(
        category: str | None = None,
        query: str | None = None,
        includeBrowserNodes: bool = True,
    ) -> dict[str, Any]:
        """List available GFlow node types with category, description, and browser requirement."""
        spec_map = await _fetch_all_node_specs(hub)
        q_terms = (query or "").strip().casefold().split()
        items: list[dict[str, Any]] = []
        for spec in spec_map.values():
            if category and str(spec.get("category") or "").casefold() != category.strip().casefold():
                continue
            requires_page = bool(spec.get("requiresPage"))
            if not includeBrowserNodes and requires_page:
                continue
            if q_terms:
                haystack = " ".join([
                    str(spec.get("type") or ""),
                    str(spec.get("label") or ""),
                    str(spec.get("description") or ""),
                    str(spec.get("category") or ""),
                    " ".join(str(k) for k in (spec.get("keywords") or [])),
                ]).casefold()
                if not all(term in haystack for term in q_terms):
                    continue
            items.append({
                "type": spec.get("type"),
                "label": spec.get("label"),
                "category": spec.get("category"),
                "description": spec.get("description"),
                "requiresPage": requires_page,
                "isContainer": bool(spec.get("isContainer")),
                "outputHandles": [h.get("id") for h in (spec.get("outputHandles") or []) if isinstance(h, dict)],
                "available": spec.get("available", True),
            })
        items.sort(key=lambda item: (str(item.get("category") or ""), str(item.get("type") or "")))
        return {"count": len(items), "nodes": items}

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def describe_node(nodeType: str) -> dict[str, Any]:
        """Return the complete schema, defaultConfig, parameters, outputSchema, and handles of a node type."""
        spec_map = await _fetch_all_node_specs(hub)
        spec = spec_map.get((nodeType or "").strip())
        if not spec:
            return {
                "found": False,
                "error": f"Unknown node type {nodeType!r}. Call list_node_specs to discover valid types.",
            }
        return {"found": True, "spec": spec}

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_recipes() -> dict[str, Any]:
        """List all built-in workflow blueprint recipes (including general-purpose full & incremental API sync)."""
        recipes = []
        for pattern, recipe in RECIPES.items():
            recipes.append({
                "pattern": pattern,
                "title": recipe.get("title"),
                "badge": recipe.get("badge"),
                "shortLabel": recipe.get("shortLabel"),
                "whenToUse": recipe.get("whenToUse"),
                "realWorldScenarios": recipe.get("realWorldScenarios") or [],
            })
        return {"count": len(recipes), "recipes": recipes}

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def get_recipe(pattern: str) -> dict[str, Any]:
        """Get the full blueprint (inputs, stateSchema, nodes, pitfalls, adaptationChecklist) for a recipe."""
        recipe = load_recipe_blueprint(pattern)
        if not recipe:
            return {
                "found": False,
                "error": f"Unknown recipe pattern {pattern!r}. Available: {', '.join(RECIPES.keys())}",
            }
        return {"found": True, "recipe": recipe}

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_runtimes() -> dict[str, Any]:
        """List configured execution runtimes (including virtual non-browser rt_none and optional browsers)."""
        data = await hub.request_json("GET", "/desktop/runtimes")
        runtimes = list(data.get("runtimes") or []) if isinstance(data, dict) else []
        return {
            "nonBrowserRuntime": {
                "id": "rt_none",
                "name": "无浏览器引擎 (HTTP/Python)",
                "kind": "none",
                "alwaysAvailable": True,
            },
            "browserRuntimes": runtimes,
        }

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_proxies() -> dict[str, Any]:
        """List configured HTTP/SOCKS proxy profiles."""
        return await hub.request_json("GET", "/desktop/proxies")

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_output_targets() -> dict[str, Any]:
        """List configured Data Center output targets (local SQLite plus optional webhook/Kafka/RabbitMQ/Redis)."""
        data = await hub.request_json("GET", "/desktop/output-targets")
        targets = list(data.get("targets") or []) if isinstance(data, dict) else []
        return {
            "builtInTarget": {
                "id": "local_db",
                "name": "Data Center SQLite (Built-in)",
                "kind": "local_db",
            },
            "externalTargets": targets,
        }

    # =========================================================================
    # 3. Code Flows, Shared Modules & Encrypted Secret Profiles
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_shared_modules() -> dict[str, Any]:
        """List all saved shared Python modules (`from shared.<name> import ...`) and referencing Code Flows."""
        return await hub.list_shared_modules()

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def get_shared_module(name: str) -> dict[str, Any]:
        """Get full source code, version, and referencing Code Flows for a shared Python module."""
        return await hub.get_shared_module(name)

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def save_shared_module(
        name: str,
        code: str,
        description: str | None = None,
        expectedVersion: int | None = None,
    ) -> dict[str, Any]:
        """Create or update a syntax-checked shared Python module materialized at `shared/<name>.py`."""
        return await hub.save_shared_module(
            name,
            code=code,
            description=description,
            expected_version=expectedVersion,
        )

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def delete_shared_module(name: str) -> dict[str, Any]:
        """Delete a shared Python module from Product Hub."""
        return await hub.delete_shared_module(name)

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_secret_profiles() -> dict[str, Any]:
        """List saved encrypted API credential profiles (masked previews ONLY; raw secret values are NEVER returned)."""
        return await hub.list_secret_profiles()

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def save_secret_profile(
        name: str,
        fields: dict[str, Any] | None = None,
        description: str | None = None,
        deleteFields: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create or update an encrypted secret profile (omitted/empty fields preserve existing values; raw values are NEVER returned)."""
        return await hub.save_secret_profile(
            name,
            description=description,
            fields=fields,
            delete_fields=deleteFields,
        )

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def delete_secret_profile(nameOrId: str) -> dict[str, Any]:
        """Delete a saved secret profile by name or ID."""
        return await hub.delete_secret_profile(nameOrId)

    @mcp.tool(annotations=_WRITE_CREATE)
    async def create_code_flow(
        name: str,
        entryCode: str,
        description: str = "",
        inputs: list[dict[str, Any]] | None = None,
        outputs: list[dict[str, Any]] | None = None,
        requiredSecrets: list[str] | None = None,
        sharedModules: list[str] | None = None,
        dependsOn: list[str] | None = None,
        autoTriggerOnUpstream: bool = False,
        timeoutSeconds: int = 1800,
        ruleId: str | None = None,
    ) -> dict[str, Any]:
        """Create and persist a first-class Code Flow (`flowKind='code'`, subprocess-isolated, `ctx.*` SDK).

        Default choice for API sync, pagination, signing/decryption, data cleaning, and DB/LLM/OCR flows.
        Entry code must define `def run(ctx):` (or `async def run(ctx):`).
        """
        wf_id = (ruleId or "").strip() or f"wf_{uuid.uuid4().hex[:12]}"
        wf_payload: dict[str, Any] = {
            "kind": "code_flow",
            "version": "1.0",
            "id": wf_id,
            "name": name.strip() or "Untitled Code Flow",
            "description": description.strip(),
            "entryCode": entryCode,
            "inputs": list(inputs or []),
            "outputs": list(outputs or []),
            "requiredSecrets": list(requiredSecrets or []),
            "sharedModules": list(sharedModules or []),
            "dependsOn": list(dependsOn or []),
            "autoTriggerOnUpstream": bool(autoTriggerOnUpstream),
            "timeoutSeconds": int(timeoutSeconds),
            "browserMode": "none",
        }
        saved = await hub.request_json(
            "POST",
            "/desktop/rules",
            json_body={"workflow": wf_payload, "runtimeId": "rt_none"},
        )
        return {"ok": True, "rule": saved, "flowKind": "code", "requiresBrowser": False}

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def update_code_flow(
        ruleId: str,
        entryCode: str | None = None,
        name: str | None = None,
        description: str | None = None,
        inputs: list[dict[str, Any]] | None = None,
        outputs: list[dict[str, Any]] | None = None,
        requiredSecrets: list[str] | None = None,
        sharedModules: list[str] | None = None,
        dependsOn: list[str] | None = None,
        autoTriggerOnUpstream: bool | None = None,
        timeoutSeconds: int | None = None,
        expectedVersion: int | None = None,
    ) -> dict[str, Any]:
        """Update an existing Code Flow (creating an immutable snapshot). Supports optimistic concurrency via `expectedVersion`."""
        existing_rule = await hub.request_json("GET", f"/desktop/rules/{ruleId}")
        cur_wf = dict(existing_rule.get("workflow") or {})
        if cur_wf.get("kind") != "code_flow":
            if entryCode is None:
                raise ValueError(f"Rule '{ruleId}' is not a Code Flow; pass `entryCode` to convert it.")
            cur_wf = {
                "kind": "code_flow",
                "version": "1.0",
                "id": ruleId,
                "name": existing_rule.get("name") or ruleId,
                "description": existing_rule.get("description") or "",
                "entryCode": entryCode,
                "inputs": [],
                "outputs": [],
                "requiredSecrets": [],
                "sharedModules": [],
                "dependsOn": [],
                "autoTriggerOnUpstream": False,
                "timeoutSeconds": 1800,
                "browserMode": "none",
            }
        if entryCode is not None:
            cur_wf["entryCode"] = entryCode
        if name is not None:
            cur_wf["name"] = name.strip()
        if description is not None:
            cur_wf["description"] = description.strip()
        if inputs is not None:
            cur_wf["inputs"] = list(inputs)
        if outputs is not None:
            cur_wf["outputs"] = list(outputs)
        if requiredSecrets is not None:
            cur_wf["requiredSecrets"] = list(requiredSecrets)
        if sharedModules is not None:
            cur_wf["sharedModules"] = list(sharedModules)
        if dependsOn is not None:
            cur_wf["dependsOn"] = list(dependsOn)
        if autoTriggerOnUpstream is not None:
            cur_wf["autoTriggerOnUpstream"] = bool(autoTriggerOnUpstream)
        if timeoutSeconds is not None:
            cur_wf["timeoutSeconds"] = int(timeoutSeconds)
        cur_wf["id"] = ruleId
        cur_wf["kind"] = "code_flow"
        cur_wf["browserMode"] = "none"

        body: dict[str, Any] = {"workflow": cur_wf, "runtimeId": "rt_none"}
        eff_ver = expectedVersion if expectedVersion is not None else existing_rule.get("version")
        if eff_ver is not None:
            body["expectedVersion"] = eff_ver
        saved = await hub.request_json("PUT", f"/desktop/rules/{ruleId}", json_body=body)
        return {"ok": True, "rule": saved, "flowKind": "code", "requiresBrowser": False}

    @mcp.tool(annotations=_EXEC_SANDBOXED)
    async def dry_run_code_flow(
        ruleId: str | None = None,
        workflow: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        timeoutSeconds: float | None = None,
    ) -> dict[str, Any]:
        """Dry-run a Code Flow in an isolated subprocess with zero real DB/KV/checkpoint/dedupe side effects.

        Provide either `ruleId` (saved Code Flow) or inline `workflow` dict (`kind: 'code_flow'`).
        Caches results for follow-up `inspect_step` and `review_output` calls.
        """
        if workflow is not None:
            result = await hub.dry_run_inline_code_flow(
                workflow,
                inputs=inputs or {},
                timeout_seconds=timeoutSeconds,
            )
        elif ruleId:
            result = await hub.dry_run_rule(
                ruleId,
                inputs=inputs or {},
                timeout_seconds=timeoutSeconds,
            )
        else:
            return {"ok": False, "error": "Provide either ruleId or workflow."}

        run_id = str(result.get("runId") or f"dry_{uuid.uuid4().hex[:12]}")
        result["runId"] = run_id
        dry_runs.put(run_id, result)
        stages = result.get("stages") or result.get("traces") or []
        return {
            "ok": result.get("status") == "completed",
            "runId": run_id,
            "ruleId": result.get("ruleId") or ruleId,
            "flowKind": "code",
            "status": result.get("status"),
            "durationMs": result.get("durationMs"),
            "error": result.get("error"),
            "result": sample_value(result.get("result")),
            "stages": stages,
            "steps": [_summarize_trace(s) for s in stages],
            "datasets": _summarize_datasets(result.get("datasets")),
            "outputSamples": output_samples(result),
            "logs": (result.get("logs") or [])[-50:],
            "dryRun": True,
        }

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_flow_snapshots(ruleId: str) -> dict[str, Any]:
        """List immutable saved version snapshots for a Code Flow."""
        return await hub.list_flow_snapshots(ruleId)

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def rollback_flow_snapshot(ruleId: str, version: int) -> dict[str, Any]:
        """Roll back a Code Flow to a previous immutable snapshot version (creates a new version)."""
        rolled = await hub.rollback_flow_snapshot(ruleId, version)
        return {"ok": True, "rule": rolled, "rolledBackToVersion": int(version)}

    # =========================================================================
    # 4. Workflow Management (流程管理)
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_workflows() -> dict[str, Any]:
        """List all saved workflows (rules) in 流程管理."""
        return await hub.request_json("GET", "/desktop/rules")

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def get_workflow(ruleId: str) -> dict[str, Any]:
        """Fetch a single saved workflow rule by ID, including full GFlow IR and metadata."""
        return await hub.request_json("GET", f"/desktop/rules/{ruleId}")

    @mcp.tool(annotations=_WRITE_CREATE)
    async def create_workflow(
        name: str,
        description: str = "",
        browserMode: Literal["none", "auto", "always"] = "none",
        inputs: list[dict[str, Any]] | None = None,
        stateSchema: list[dict[str, Any]] | None = None,
        ruleId: str | None = None,
        runtimeId: str | None = None,
    ) -> dict[str, Any]:
        """Create and persist a new validated workflow with a flow.start entry node.

        Defaults to browserMode='none' for general-purpose HTTP/API/Python/Cache dataflows.
        Follow with upsert_nodes to add workflow nodes cleanly.
        """
        spec_map = await _fetch_all_node_specs(hub)
        wf_id = (ruleId or "").strip() or f"wf_{uuid.uuid4().hex[:12]}"
        base_dict: dict[str, Any] = {
            "version": "1.0",
            "id": wf_id,
            "name": name.strip() or "Untitled Dataflow",
            "description": description.strip(),
            "settings": {"browserMode": browserMode},
            "inputs": [FieldSchema.model_validate(item).model_dump() for item in (inputs or [])],
            "stateSchema": [
                StateSlotDef.model_validate(item).model_dump()
                for item in (stateSchema if stateSchema is not None else [{"name": "items", "type": "array", "initialValue": []}])
            ],
            "nodes": [],
            "edges": [],
        }
        builder = CanvasGraphBuilder(base_dict, installed_specs=list(spec_map.values()))
        builder.ensure_start_node()
        _sync_browser_mode(builder.workflow, browserMode)
        saved = await hub.request_json(
            "POST",
            "/desktop/rules",
            json_body={"workflow": builder.snapshot_dict(), "runtimeId": runtimeId},
        )
        return {
            "ok": True,
            "rule": saved,
            "topology": builder.topology_summary(),
            "requiresBrowser": workflow_requires_browser(builder.workflow),
        }

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def save_workflow(
        workflow: dict[str, Any],
        ruleId: str | None = None,
        runtimeId: str | None = None,
        expectedVersion: int | None = None,
    ) -> dict[str, Any]:
        """Save or overwrite a complete GFlow v1.0 workflow JSON in 流程管理.

        Optionally pass `expectedVersion` for optimistic concurrency control (returns HTTP 409 on conflict).
        """
        normalized = GFlowWorkflow.model_validate(workflow).model_dump(mode="json")
        target_id = (ruleId or normalized.get("id") or "").strip()
        body: dict[str, Any] = {"workflow": normalized, "runtimeId": runtimeId}
        if expectedVersion is not None:
            body["expectedVersion"] = expectedVersion
        if target_id:
            normalized["id"] = target_id
            saved = await hub.request_json(
                "PUT",
                f"/desktop/rules/{target_id}",
                json_body=body,
            )
        else:
            saved = await hub.request_json(
                "POST",
                "/desktop/rules",
                json_body=body,
            )
        wf_model = GFlowWorkflow.model_validate(saved["workflow"])
        return {
            "ok": True,
            "rule": saved,
            "requiresBrowser": workflow_requires_browser(wf_model),
        }

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def upsert_nodes(
        ruleId: str,
        nodes: list[dict[str, Any]],
        connectEdges: list[dict[str, str]] | None = None,
        name: str | None = None,
        description: str | None = None,
        browserMode: Literal["none", "auto", "always"] | None = None,
        inputs: list[dict[str, Any]] | None = None,
        stateSchema: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically add or update nodes in a saved workflow using CanvasGraphBuilder.

        Validates every node against protocol/node-specs.json, checks container scoping,
        wires connectFromId/connectFromHandle edges, calculates visual layout coordinates,
        and persists the updated workflow back to 流程管理.

        Each item in `nodes` accepts:
          - id (str, required)
          - type (str, required, e.g. 'net.http_request', 'code.script', 'io.cache', 'output.emit')
          - label (str, optional)
          - slug (str, optional, defaults to id)
          - config (dict, optional)
          - parentId (str | None, optional, for nodes inside container nodes)
          - connectFromId (str | None, optional, upstream node ID/slug)
          - connectFromHandle (str, optional, default 'out'; e.g. 'if_true', 'else', 'body', 'catch')
          - policy (dict, optional)
        """
        existing_rule = await hub.request_json("GET", f"/desktop/rules/{ruleId}")
        spec_map = await _fetch_all_node_specs(hub)
        builder = CanvasGraphBuilder(existing_rule["workflow"], installed_specs=list(spec_map.values()))

        if name is not None or description is not None:
            builder.set_meta(name or builder.workflow.name, description if description is not None else builder.workflow.description)
        if browserMode is not None:
            _sync_browser_mode(builder.workflow, browserMode)
        if inputs is not None:
            builder.workflow.inputs = [FieldSchema.model_validate(item) for item in inputs]
        if stateSchema is not None:
            builder.workflow.stateSchema = [StateSlotDef.model_validate(item) for item in stateSchema]

        try:
            summaries, _ = builder.upsert_nodes(nodes)
            for edge_spec in (connectEdges or []):
                builder.connect_nodes(
                    source_id=str(edge_spec.get("source") or edge_spec.get("sourceId") or ""),
                    target_id=str(edge_spec.get("target") or edge_spec.get("targetId") or ""),
                    source_handle=str(edge_spec.get("sourceHandle") or "out"),
                    target_handle=str(edge_spec.get("targetHandle") or "in"),
                )
        except BatchUpsertError as exc:
            return {
                "ok": False,
                "error": str(exc),
                "failedIndex": exc.failed_index,
                "failedNodeId": exc.failed_node_id,
                "scopeIssues": exc.scope_issues,
            }
        except (ConnectionScopeError, ValueError) as exc:
            return {
                "ok": False,
                "error": str(exc),
                "scopeIssues": [exc.issue] if isinstance(exc, ConnectionScopeError) else [],
            }

        put_body: dict[str, Any] = {
            "workflow": builder.snapshot_dict(),
            "runtimeId": existing_rule.get("runtimeId"),
        }
        if existing_rule.get("version") is not None:
            put_body["expectedVersion"] = existing_rule["version"]
        saved = await hub.request_json(
            "PUT",
            f"/desktop/rules/{ruleId}",
            json_body=put_body,
        )
        return {
            "ok": True,
            "ruleId": saved["id"],
            "version": saved.get("version"),
            "upsertedNodes": summaries,
            "topology": builder.topology_summary(),
            "requiresBrowser": workflow_requires_browser(builder.workflow),
        }

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def remove_node(ruleId: str, nodeId: str) -> dict[str, Any]:
        """Remove a node (and any nested children / incident edges) from a saved workflow."""
        existing_rule = await hub.request_json("GET", f"/desktop/rules/{ruleId}")
        spec_map = await _fetch_all_node_specs(hub)
        builder = CanvasGraphBuilder(existing_rule["workflow"], installed_specs=list(spec_map.values()))
        patches = builder.remove_node(nodeId)
        if not patches:
            return {"ok": False, "error": f"Node {nodeId!r} not found in workflow {ruleId!r}."}
        put_body: dict[str, Any] = {
            "workflow": builder.snapshot_dict(),
            "runtimeId": existing_rule.get("runtimeId"),
        }
        if existing_rule.get("version") is not None:
            put_body["expectedVersion"] = existing_rule["version"]
        saved = await hub.request_json(
            "PUT",
            f"/desktop/rules/{ruleId}",
            json_body=put_body,
        )
        return {
            "ok": True,
            "ruleId": saved["id"],
            "version": saved.get("version"),
            "removedNodeId": nodeId,
            "topology": builder.topology_summary(),
        }

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def delete_workflow(ruleId: str) -> dict[str, Any]:
        """Delete a workflow rule from 流程管理."""
        return await hub.request_json("DELETE", f"/desktop/rules/{ruleId}")

    # =========================================================================
    # 4. Dry-Run & Quality Verification
    # =========================================================================

    @mcp.tool(annotations=_EXEC_SANDBOXED)
    async def dry_run_workflow(
        ruleId: str | None = None,
        workflow: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        sampleLimit: int | None = None,
        maxIterationsCap: int | None = 50,
        headless: bool = True,
    ) -> dict[str, Any]:
        """Execute a workflow in sandboxed dry-run mode.

        Built-in side-effect sinks are isolated: output.emit skips Data Center/external delivery,
        io.cache uses an ephemeral isolated SQLite clone (even for Redis/Memcached profiles),
        io.file writes go to a temporary sandbox directory, and io.database writes, net.notify,
        and system.shell are blocked and return simulated previews. Any code.script nodes are
        reported in `unverifiedSideEffectNodes` because arbitrary code cannot be statically verified.

        Provide either `ruleId` (loads saved workflow from 流程管理) or an inline `workflow` dict.
        Returns runId, status, step trace summaries, datasets summary, dryRunIsolation metadata,
        and outputSamples for follow-up `inspect_step` and `review_output` calls.
        """
        if workflow is None:
            if not ruleId:
                return {"ok": False, "error": "Provide either ruleId or workflow."}
            rule = await hub.request_json("GET", f"/desktop/rules/{ruleId}")
            wf_payload = rule["workflow"]
        else:
            wf_payload = workflow

        if isinstance(wf_payload, dict) and wf_payload.get("kind") == "code_flow":
            return await dry_run_code_flow(
                ruleId=ruleId if workflow is None else None,
                workflow=wf_payload if workflow is not None else None,
                inputs=inputs,
            )

        run_req: dict[str, Any] = {
            "workflow": wf_payload,
            "inputs": inputs or {},
            "headless": headless,
            "captureStepFrames": False,
            "captureStepScreenshots": False,
            "captureStepInputs": False,
            "sampleLimit": sampleLimit,
            "maxIterationsCap": maxIterationsCap,
            "autoSkipHumanCheckpoints": True,
            "allowOutputDelivery": False,
            "dryRun": True,
        }
        result = await hub.request_json("POST", "/runs", json_body=run_req, timeout=180.0)
        run_id = str(result.get("runId") or f"dry_{uuid.uuid4().hex[:12]}")
        result["runId"] = run_id
        dry_runs.put(run_id, result)

        traces = result.get("traces") or []
        failed_steps = [
            {"nodeId": tr.get("nodeId"), "slug": tr.get("slug"), "error": tr.get("error")}
            for tr in traces
            if tr.get("status") == "error"
        ]
        dry_meta = result.get("dryRunMeta") or {}
        simulated_nodes = list(dry_meta.get("simulatedSideEffectNodes") or [])
        unverified_nodes = list(dry_meta.get("unverifiedSideEffectNodes") or [])
        isolated_sinks = list(dry_meta.get("isolatedSinks") or [
            "output.emit",
            "io.cache",
            "io.file(writes)",
            "io.database(writes)",
            "net.notify",
            "system.shell",
        ])
        return {
            "ok": result.get("status") == "completed",
            "runId": run_id,
            "status": result.get("status"),
            "durationMs": result.get("durationMs"),
            "error": result.get("error"),
            "failedSteps": failed_steps,
            "steps": [_summarize_trace(tr) for tr in traces],
            "datasets": _summarize_datasets(result.get("datasets")),
            "outputSamples": output_samples(result),
            "stateSnapshot": sample_value(result.get("state") or result.get("stateSnapshot") or {}),
            "dryRunIsolation": {
                "isolatedSinks": isolated_sinks,
                "simulatedSideEffectNodes": simulated_nodes,
                "unverifiedSideEffectNodes": unverified_nodes,
            },
            "simulatedSideEffectNodes": simulated_nodes,
            "unverifiedSideEffectNodes": unverified_nodes,
        }

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def inspect_step(runId: str, nodeIdOrSlug: str) -> dict[str, Any]:
        """Inspect the full trace output, status, duration, and error of a specific node in a run."""
        run = dry_runs.get(runId)
        if run is None:
            try:
                run = await hub.request_json("GET", f"/desktop/tasks/{runId}")
            except ProductHubApiError:
                return {"found": False, "error": f"Run {runId!r} not found in dry-run cache or Task Center."}

        traces = run.get("stages") or run.get("traces") or []
        matches = [
            tr for tr in traces
            if tr.get("nodeId") == nodeIdOrSlug
            or tr.get("slug") == nodeIdOrSlug
            or tr.get("id") == nodeIdOrSlug
            or tr.get("name") == nodeIdOrSlug
        ]
        if not matches:
            available = sorted({
                str(tr.get("slug") or tr.get("nodeId") or tr.get("name") or tr.get("id"))
                for tr in traces
            })
            return {
                "found": False,
                "runId": runId,
                "error": f"Step {nodeIdOrSlug!r} not found. Available steps: {available}",
            }
        return {
            "found": True,
            "runId": runId,
            "matchCount": len(matches),
            "traces": [
                {
                    "id": tr.get("id") or tr.get("nodeId"),
                    "name": tr.get("name") or tr.get("slug"),
                    "nodeId": tr.get("nodeId") or tr.get("id"),
                    "slug": tr.get("slug") or tr.get("name"),
                    "nodeType": tr.get("nodeType") or "code.stage",
                    "label": tr.get("label"),
                    "status": tr.get("status"),
                    "durationMs": tr.get("durationMs"),
                    "error": tr.get("error"),
                    "metrics": tr.get("metrics"),
                    "datasets": tr.get("datasets"),
                    "logs": (tr.get("logs") or [])[-30:] if isinstance(tr.get("logs"), list) else None,
                    "output": sample_value(tr.get("output")) if "output" in tr else None,
                }
                for tr in matches[-5:]
            ],
        }

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def review_output(
        runId: str,
        decision: Literal["accept", "repair"],
        reason: str,
        checks: list[dict[str, Any]] | None = None,
        expectsData: bool = True,
    ) -> dict[str, Any]:
        """Run structured quality checks (minRecords >= 0, optional maxRecords, requiredFields, uniqueBy, urlFields, minTextLengths)
        on a dry_run_workflow or Task Center runId using flow_kit.quality.review_output.
        Rejects runs whose status != 'completed' even if partial rows were emitted.
        """
        run = dry_runs.get(runId)
        if run is None:
            try:
                task = await hub.request_json("GET", f"/desktop/tasks/{runId}")
                datasets = dict(task.get("datasets") or {})
                if not datasets:
                    rec_resp = await hub.request_json(
                        "GET",
                        "/desktop/data/records",
                        params={"runId": runId, "limit": 200},
                    )
                    for rec in rec_resp.get("records") or []:
                        ds_name = str(rec.get("datasetName") or "default")
                        datasets.setdefault(ds_name, []).append(rec.get("payload"))
                run = {
                    "runId": runId,
                    "status": task.get("status"),
                    "error": task.get("errorMessage"),
                    "traces": task.get("traces") or [],
                    "datasets": datasets,
                }
            except ProductHubApiError:
                return {
                    "ok": False,
                    "status": "needs_repair",
                    "error": f"Run {runId!r} not found. Run dry_run_workflow or run_workflow_task first.",
                }

        parsed_checks = [OutputCheck.model_validate(item) for item in (checks or [])]
        review = OutputReview(
            runId=runId,
            decision=decision,
            reason=reason,
            checks=parsed_checks,
        )
        return evaluate_output_review(review, run, expects_data=expectsData)

    # =========================================================================
    # 5. Task Center (任务中心)
    # =========================================================================

    @mcp.tool(annotations=_EXEC_SANDBOXED)
    async def run_workflow_task(
        ruleId: str,
        inputs: dict[str, Any] | None = None,
        runtimeId: str | None = None,
        headless: bool | None = None,
        proxyMode: Literal["inherit", "default", "profile", "direct"] = "inherit",
        proxyId: str | None = None,
        waitForCompletion: bool = True,
        pollTimeoutSec: float = 120.0,
    ) -> dict[str, Any]:
        """Submit a workflow for persistent execution in 任务中心 (writes to Data Center & persistent cache).

        Supports passing runtime `inputs` (e.g. {'syncMode': 'full'} or {'syncMode': 'incremental'}).
        When waitForCompletion=True (default), waits until the task finishes and returns final status,
        datasets summary, and Data Center record count for this runId.
        """
        payload: dict[str, Any] = {
            "ruleId": ruleId,
            "inputs": inputs or {},
            "proxyMode": proxyMode,
        }
        if runtimeId is not None:
            payload["runtimeId"] = runtimeId
        if headless is not None:
            payload["headless"] = headless
        if proxyId is not None:
            payload["proxyId"] = proxyId

        submitted = await hub.request_json("POST", "/desktop/tasks/run", json_body=payload)
        run_id = str(submitted.get("runId") or "")
        if not waitForCompletion or not run_id:
            return {"ok": True, "task": submitted}

        deadline = time.monotonic() + max(5.0, float(pollTimeoutSec))
        detail = submitted
        while time.monotonic() < deadline:
            detail = await hub.request_json("GET", f"/desktop/tasks/{run_id}")
            if detail.get("status") in _TERMINAL_TASK_STATUSES:
                break
            await asyncio.sleep(0.35)

        records_info = await hub.request_json(
            "GET",
            "/desktop/data/records",
            params={"runId": run_id, "limit": 10},
        )
        return {
            "ok": detail.get("status") == "completed",
            "runId": run_id,
            "status": detail.get("status"),
            "ruleId": detail.get("ruleId"),
            "ruleName": detail.get("ruleName"),
            "flowKind": detail.get("flowKind") or "graph",
            "runtimeId": detail.get("runtimeId"),
            "durationMs": detail.get("durationMs"),
            "totalRows": detail.get("totalRows"),
            "errorMessage": detail.get("errorMessage"),
            "datasets": _summarize_datasets(detail.get("datasets")),
            "stages": detail.get("stages") or [],
            "steps": [_summarize_trace(tr) for tr in (detail.get("traces") or [])],
            "dataCenterRecordsForRun": {
                "total": records_info.get("total", 0),
                "sample": [
                    {
                        "id": r.get("id"),
                        "datasetName": r.get("datasetName"),
                        "emittedAt": r.get("emittedAt"),
                        "payload": r.get("payload"),
                    }
                    for r in (records_info.get("records") or [])[:5]
                ],
            },
        }

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_tasks(
        page: int = 1,
        pageSize: int = 20,
        q: str = "",
        status: Literal["queued", "running", "pausing", "paused", "completed", "failed", "stopped"] | None = None,
    ) -> dict[str, Any]:
        """List tasks in 任务中心 with optional search query and status filter."""
        return await hub.request_json(
            "GET",
            "/desktop/tasks",
            params={"page": page, "pageSize": pageSize, "q": q, "status": status},
        )

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def get_task(runId: str) -> dict[str, Any]:
        """Get detailed status, traces, and dataset summary for a Task Center run."""
        detail = await hub.request_json("GET", f"/desktop/tasks/{runId}")
        return {
            "runId": detail.get("runId"),
            "ruleId": detail.get("ruleId"),
            "ruleName": detail.get("ruleName"),
            "flowKind": detail.get("flowKind") or "graph",
            "runtimeId": detail.get("runtimeId"),
            "runtimeName": detail.get("runtimeName"),
            "status": detail.get("status"),
            "startedAt": detail.get("startedAt"),
            "finishedAt": detail.get("finishedAt"),
            "durationMs": detail.get("durationMs"),
            "totalRows": detail.get("totalRows"),
            "errorMessage": detail.get("errorMessage"),
            "datasets": _summarize_datasets(detail.get("datasets")),
            "stages": detail.get("stages") or [],
            "steps": [_summarize_trace(tr) for tr in (detail.get("traces") or [])],
        }

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def pause_task(runId: str) -> dict[str, Any]:
        """Pause a running task in 任务中心."""
        return await hub.request_json("POST", f"/desktop/tasks/{runId}/pause")

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def resume_task(runId: str) -> dict[str, Any]:
        """Resume a paused task in 任务中心."""
        return await hub.request_json("POST", f"/desktop/tasks/{runId}/resume")

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def stop_task(runId: str) -> dict[str, Any]:
        """Stop/cancel a queued or running task in 任务中心."""
        return await hub.request_json("POST", f"/desktop/tasks/{runId}/stop")

    # =========================================================================
    # 6. Scheduler (计划任务)
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def preview_schedule(
        mode: Literal["once", "interval", "window_interval", "cron", "daily", "weekly"],
        config: dict[str, Any],
        timezone: str = "local",
        count: int = 5,
    ) -> dict[str, Any]:
        """Preview the next upcoming trigger timestamps for a schedule configuration."""
        norm_mode, norm_cfg = _normalize_schedule_args(mode, config)
        return await hub.request_json(
            "POST",
            "/desktop/schedules/preview",
            json_body={"mode": norm_mode, "config": norm_cfg, "timezone": timezone, "count": count},
        )

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def list_schedules() -> dict[str, Any]:
        """List all scheduled tasks in 计划任务."""
        return await hub.request_json("GET", "/desktop/schedules")

    @mcp.tool(annotations=_WRITE_CREATE)
    async def create_schedule(
        ruleId: str,
        mode: Literal["once", "interval", "window_interval", "cron", "daily", "weekly"],
        config: dict[str, Any],
        name: str | None = None,
        enabled: bool = True,
        timezone: str = "local",
        inputs: dict[str, Any] | None = None,
        runtimeId: str | None = None,
        headless: bool | None = None,
        overlapPolicy: Literal["skip", "queue"] = "skip",
        misfirePolicy: Literal["skip", "run_once_if_within", "ask"] = "skip",
        misfireGraceSec: int = 1800,
        proxyMode: Literal["inherit", "default", "profile", "direct"] = "inherit",
        proxyId: str | None = None,
        idempotencyKey: str | None = None,
    ) -> dict[str, Any]:
        """Create a recurring or one-shot schedule in 计划任务.

        Native modes & config examples:
          - cron (daily/weekday/monthly): {'expression': '30 15 * * 1-5', 'jitterSec': 0}
          - interval: {'every': 30, 'unit': 'minutes', 'jitterSec': 0}
          - window_interval: {'every': 15, 'unit': 'minutes', 'timeWindows': [{'start': '09:30', 'end': '15:00'}], 'weekdays': [1,2,3,4,5]}
          - once: {'runAt': '2026-12-10T09:00:00'}
        Convenience aliases 'daily' ({'hour': 15, 'minute': 30}) and 'weekly' ({'daysOfWeek': [1,2,3,4,5], 'hour': 16, 'minute': 0}) are normalized to cron.
        Optionally provide `idempotencyKey` to safely deduplicate retries without creating duplicate schedules.
        """
        norm_mode, norm_cfg = _normalize_schedule_args(mode, config)
        payload: dict[str, Any] = {
            "name": name,
            "ruleId": ruleId,
            "enabled": enabled,
            "mode": norm_mode,
            "config": norm_cfg,
            "timezone": timezone,
            "inputs": inputs or {},
            "runtimeId": runtimeId,
            "headless": headless,
            "overlapPolicy": overlapPolicy,
            "misfirePolicy": misfirePolicy,
            "misfireGraceSec": misfireGraceSec,
            "proxyMode": proxyMode,
            "proxyId": proxyId,
            "createdBy": "mcp",
        }
        if idempotencyKey is not None and idempotencyKey.strip():
            payload["idempotencyKey"] = idempotencyKey.strip()
        return await hub.request_json("POST", "/desktop/schedules", json_body=payload)

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def update_schedule(
        scheduleId: str,
        ruleId: str,
        mode: Literal["once", "interval", "window_interval", "cron", "daily", "weekly"],
        config: dict[str, Any],
        name: str | None = None,
        enabled: bool = True,
        timezone: str = "local",
        inputs: dict[str, Any] | None = None,
        runtimeId: str | None = None,
        headless: bool | None = None,
        overlapPolicy: Literal["skip", "queue"] = "skip",
        misfirePolicy: Literal["skip", "run_once_if_within", "ask"] = "skip",
        misfireGraceSec: int = 1800,
        proxyMode: Literal["inherit", "default", "profile", "direct"] = "inherit",
        proxyId: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing schedule in 计划任务."""
        norm_mode, norm_cfg = _normalize_schedule_args(mode, config)
        payload: dict[str, Any] = {
            "name": name,
            "ruleId": ruleId,
            "enabled": enabled,
            "mode": norm_mode,
            "config": norm_cfg,
            "timezone": timezone,
            "inputs": inputs or {},
            "runtimeId": runtimeId,
            "headless": headless,
            "overlapPolicy": overlapPolicy,
            "misfirePolicy": misfirePolicy,
            "misfireGraceSec": misfireGraceSec,
            "proxyMode": proxyMode,
            "proxyId": proxyId,
            "createdBy": "mcp",
        }
        return await hub.request_json("PUT", f"/desktop/schedules/{scheduleId}", json_body=payload)

    @mcp.tool(annotations=_WRITE_IDEMPOTENT)
    async def toggle_schedule(scheduleId: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a schedule in 计划任务."""
        return await hub.request_json(
            "PATCH",
            f"/desktop/schedules/{scheduleId}/enabled",
            json_body={"enabled": enabled},
        )

    @mcp.tool(annotations=_EXEC_SANDBOXED)
    async def run_schedule_now(scheduleId: str, waitForCompletion: bool = False) -> dict[str, Any]:
        """Trigger a schedule immediately and enqueue its task in 任务中心."""
        res = await hub.request_json("POST", f"/desktop/schedules/{scheduleId}/run-now")
        task_obj = res.get("task") if isinstance(res, dict) else None
        run_id = str((task_obj or {}).get("runId") or "")
        if not waitForCompletion or not run_id:
            return res
        deadline = time.monotonic() + 120.0
        detail = task_obj or {}
        while time.monotonic() < deadline:
            detail = await hub.request_json("GET", f"/desktop/tasks/{run_id}")
            if detail.get("status") in _TERMINAL_TASK_STATUSES:
                break
            await asyncio.sleep(0.35)
        return {"schedule": res.get("schedule"), "task": detail}

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def delete_schedule(scheduleId: str) -> dict[str, Any]:
        """Delete a schedule from 计划任务."""
        return await hub.request_json("DELETE", f"/desktop/schedules/{scheduleId}")

    # =========================================================================
    # 7. Data Center (数据中心)
    # =========================================================================

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def query_data_records(
        query: str = "",
        ruleId: str | None = None,
        datasetName: str | None = None,
        runId: str | None = None,
        triggerSource: str | None = None,
        hasDeliveryError: bool | None = None,
        dateFrom: str | None = None,
        dateTo: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query emitted data records persisted in 数据中心."""
        return await hub.request_json(
            "GET",
            "/desktop/data/records",
            params={
                "query": query,
                "ruleId": ruleId,
                "datasetName": datasetName,
                "runId": runId,
                "triggerSource": triggerSource,
                "hasDeliveryError": hasDeliveryError,
                "dateFrom": dateFrom,
                "dateTo": dateTo,
                "limit": min(max(1, limit), 200),
                "offset": max(0, offset),
            },
        )

    @mcp.tool(annotations=_READ_ONLY_LOCAL)
    async def get_data_record(recordId: str) -> dict[str, Any]:
        """Fetch a single Data Center record (full payload and delivery status) by ID."""
        return await hub.request_json("GET", f"/desktop/data/records/{recordId}")

    @mcp.tool(annotations=_WRITE_CREATE)
    async def export_data_records(
        format: Literal["json", "jsonl", "csv", "xlsx"] = "json",
        outputPath: str | None = None,
        ids: list[str] | None = None,
        query: str = "",
        ruleId: str | None = None,
        datasetName: str | None = None,
        runId: str | None = None,
        triggerSource: str | None = None,
        hasDeliveryError: bool | None = None,
        dateFrom: str | None = None,
        dateTo: str | None = None,
    ) -> dict[str, Any]:
        """Export Data Center records to JSON, JSONL, CSV, or XLSX.

        If `outputPath` is provided, writes the exported bytes to disk and returns path + byteSize.
        Otherwise returns UTF-8 text content (truncated at 64 KB) for json/jsonl/csv.
        """
        payload: dict[str, Any] = {
            "format": format,
            "ids": ids,
            "query": query,
            "ruleId": ruleId,
            "datasetName": datasetName,
            "runId": runId,
            "triggerSource": triggerSource,
            "hasDeliveryError": hasDeliveryError,
            "dateFrom": dateFrom,
            "dateTo": dateTo,
        }
        raw_bytes, headers = await hub.request_bytes("POST", "/desktop/data/records/export", json_body=payload)
        result: dict[str, Any] = {
            "ok": True,
            "format": format,
            "byteSize": len(raw_bytes),
            "contentType": headers.get("content-type", ""),
        }
        if outputPath:
            target = Path(outputPath).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)
            result["outputPath"] = str(target)
        elif format == "xlsx":
            result["note"] = "Binary XLSX returned; pass outputPath to save to a file."
        else:
            text = raw_bytes.decode("utf-8", errors="replace")
            max_chars = 65536
            result["content"] = text[:max_chars]
            result["truncated"] = len(text) > max_chars
        return result

    @mcp.tool(annotations=_DESTRUCTIVE)
    async def delete_data_records(
        ids: list[str] | None = None,
        query: str = "",
        ruleId: str | None = None,
        datasetName: str | None = None,
        runId: str | None = None,
        triggerSource: str | None = None,
        hasDeliveryError: bool | None = None,
        dateFrom: str | None = None,
        dateTo: str | None = None,
        deleteCache: bool = True,
    ) -> dict[str, Any]:
        """Delete matching records from 数据中心 (and optionally purge their linked io.cache dedup keys)."""
        payload: dict[str, Any] = {
            "ids": ids,
            "query": query,
            "ruleId": ruleId,
            "datasetName": datasetName,
            "runId": runId,
            "triggerSource": triggerSource,
            "hasDeliveryError": hasDeliveryError,
            "dateFrom": dateFrom,
            "dateTo": dateTo,
            "deleteCache": deleteCache,
        }
        return await hub.request_json("POST", "/desktop/data/records/delete", json_body=payload)

    @mcp.tool(annotations=_EXEC_SANDBOXED)
    async def redeliver_data_records(
        targetId: str,
        ids: list[str] | None = None,
        query: str = "",
        ruleId: str | None = None,
        datasetName: str | None = None,
        runId: str | None = None,
        triggerSource: str | None = None,
        hasDeliveryError: bool | None = None,
        dateFrom: str | None = None,
        dateTo: str | None = None,
        deliveryMode: Literal["per_record", "batch"] = "per_record",
        wrapEnvelope: bool = True,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Redeliver matching Data Center records to a configured external output target."""
        payload: dict[str, Any] = {
            "targetId": targetId,
            "ids": ids,
            "query": query,
            "ruleId": ruleId,
            "datasetName": datasetName,
            "runId": runId,
            "triggerSource": triggerSource,
            "hasDeliveryError": hasDeliveryError,
            "dateFrom": dateFrom,
            "dateTo": dateTo,
            "deliveryMode": deliveryMode,
            "wrapEnvelope": wrapEnvelope,
            "overrides": overrides or {},
        }
        return await hub.request_json("POST", "/desktop/data/records/redeliver", json_body=payload)

    return mcp


def main() -> None:
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
