"""Shared MCP server (Streamable HTTP + stdio) for the standalone Product Hub Code-First dataflow platform.

Exposes 7 Code-First dataflow tool categories (40 tools):
1. Discovery & Capabilities (7):
   probe_http_api, recon_browser_page, inspect_browser_dom,
   list_capabilities, list_runtimes, list_proxies, list_output_targets
2. Shared Modules & Encrypted Secret Profiles (7):
   list_shared_modules, get_shared_module, save_shared_module, delete_shared_module,
   list_secret_profiles, save_secret_profile, delete_secret_profile
3. Code Flows & Snapshots (8):
   list_workflows, get_workflow, create_code_flow, update_code_flow,
   dry_run_code_flow, list_flow_snapshots, rollback_flow_snapshot, delete_workflow
4. Dry-Run & Stage Verification (2):
   inspect_step, review_output
5. Task Center (4):
   run_workflow_task, list_tasks, get_task, stop_task
6. Scheduler (7):
   preview_schedule, list_schedules, create_schedule, update_schedule,
   toggle_schedule, run_schedule_now, delete_schedule
7. Data Center (5):
   query_data_records, get_data_record, export_data_records,
   delete_data_records, redeliver_data_records

Product Attribute Center (属性中心) profile/attribute management, group governance, discovery
adoption, single-item debug, dataset batch runs, and WeMM model settings are managed exclusively
via the Product Hub Web console and backend REST APIs (`/desktop/product-intel/*`).
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import functools
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field, ValidationError, model_validator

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
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from backend.public_sanitizer import (
    sanitize_capability_profile,
    sanitize_output_target_public,
    sanitize_runtime_public,
)
from flow_kit.quality import OutputCheck, OutputReview, output_samples, review_output as evaluate_output_review
from geefox_actuator.engine.debug import sample_value
from product_hub_mcp.client import ProductHubApiError, ProductHubClient


_MAX_DRY_RUN_CACHE = 40
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "stopped"})

_CAPABILITY_SDK_METHODS: dict[str, str] = {
    "ai.llm": "ctx.llm.complete",
    "doc.ocr": "ctx.ocr.recognize",
    "io.database": "ctx.db.query / ctx.db.upsert_batch",
    "io.file": "ctx.file.read_text / ctx.file.write_text",
    "io.cache": "ctx.kv / ctx.checkpoint / ctx.dedupe",
    "net.notify": "platform channel (use ctx.http in Code Flows)",
    "net.http_request": "ctx.http",
}

_SERVER_INSTRUCTIONS = (
    "Product Hub is a Code-First dataflow platform. "
    "Choose the lightest tool matching user intent: for ad-hoc one-off API checks or data lookups, "
    "call probe_http_api or query_data_records directly without creating a flow or schedule. "
    "If a target site requires JS rendering, anti-bot stealth, or a logged-in session, call recon_browser_page "
    "and inspect_browser_dom first (read-only ephemeral browser probe); if recon uncovers a clean XHR API, still prefer "
    "a fast browserMode='none' HTTP flow, otherwise author a browserMode='managed' Code Flow using `ctx.browser.*` "
    "(and optional `browserCdpEnabled=True` escape hatch on Chromium/CloakBrowser runtimes). "
    "Call list_capabilities to discover configured platform capabilities (ai.llm, doc.ocr, io.database, "
    "io.file, io.cache, net.notify), encrypted secret profiles, shared Python modules, proxies, runtimes, "
    "and output targets in a single call. "
    "For reusable API sync, scraping, cleaning, pagination, signing/decryption, or DB/LLM/OCR pipelines, "
    "build first-class Code Flows (create_code_flow / update_code_flow) + Shared Modules "
    "(save_shared_module, imported via `from shared.<name> import ...`) + Encrypted Secret Profiles "
    "(save_secret_profile, accessed via `ctx.secrets.get(...)`) + Platform `ctx.*` SDK "
    "(`ctx.stage`, `ctx.emit`, `ctx.kv`, `ctx.checkpoint`, `ctx.dedupe`, `ctx.http`, `ctx.browser`, `ctx.db`, `ctx.llm`, `ctx.ocr`, `ctx.file`). "
    "Always verify with dry_run_code_flow -> inspect_step -> review_output before running production tasks."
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


def _summarize_datasets(
    datasets: dict[str, Any] | None,
    dataset_counts: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    counts_map = dataset_counts if isinstance(dataset_counts, dict) else {}
    all_names = list((datasets or {}).keys())
    for k in counts_map:
        if k not in (datasets or {}):
            all_names.append(k)
    for name in all_names:
        rows = (datasets or {}).get(name)
        row_list = rows if isinstance(rows, list) else []
        fields: list[str] = []
        if row_list and isinstance(row_list[0], dict):
            fields = list(row_list[0].keys())[:30]
        raw_count = counts_map.get(name)
        true_count = int(raw_count) if isinstance(raw_count, (int, float)) else len(row_list)
        result[name] = {
            "count": max(true_count, len(row_list)),
            "sampleCount": len(row_list),
            "fields": fields,
            "sample": sample_value(row_list[:3]),
        }
    return result


def _extract_node_manager_capabilities(packages_payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Build strictly allowlisted, credential-free capability summaries."""
    catalog = packages_payload.get("catalog") if isinstance(packages_payload, dict) else None
    pkgs = (
        (catalog.get("packages") if isinstance(catalog, dict) else None)
        or (packages_payload.get("packages") if isinstance(packages_payload, dict) else None)
        or []
    )
    out: dict[str, dict[str, Any]] = {}

    for pkg in pkgs:
        if not isinstance(pkg, dict):
            continue
        pkg_id = str(pkg.get("id") or "")
        if pkg_id == "builtin.cache":
            profiles = [
                sanitize_capability_profile("io.cache", p)
                for p in (pkg.get("profiles") or [])
                if isinstance(p, dict)
            ]
            out["io.cache"] = {
                "sdkMethod": _CAPABILITY_SDK_METHODS["io.cache"],
                "enabled": bool(pkg.get("enabled")),
                "status": str(pkg.get("status") or "unknown"),
                "profiles": profiles,
            }
            continue

        node_configs = pkg.get("nodeConfigs") if isinstance(pkg.get("nodeConfigs"), dict) else {}
        for cap_key in ("ai.llm", "doc.ocr", "io.database", "io.file", "net.notify", "net.http_request"):
            nc = node_configs.get(cap_key)
            if not isinstance(nc, dict):
                continue
            avail = nc.get("availability") if isinstance(nc.get("availability"), dict) else {}
            profiles = [
                sanitize_capability_profile(cap_key, p)
                for p in (nc.get("profiles") or [])
                if isinstance(p, dict)
            ]
            out[cap_key] = {
                "sdkMethod": _CAPABILITY_SDK_METHODS[cap_key],
                "enabled": bool(avail.get("enabled", pkg.get("enabled"))),
                "status": str(avail.get("status") or pkg.get("status") or "unknown"),
                "profiles": profiles,
            }
    return out


def _resolve_exports_root(export_dir: Path | str | None = None) -> Path:
    if export_dir is not None:
        return Path(export_dir).expanduser().resolve()
    env_export = os.environ.get("PRODUCT_HUB_EXPORT_DIR", "").strip()
    if env_export:
        return Path(env_export).expanduser().resolve()
    env_data = os.environ.get("PRODUCT_HUB_DATA_DIR", "").strip()
    if env_data:
        return (Path(env_data).expanduser().resolve() / "exports").resolve()
    return (_REPO_ROOT / "data" / "exports").resolve()


def _resolve_confined_export_path(raw_output_path: str, exports_root: Path) -> Path:
    """Confine `outputPath` strictly inside `exports_root`, rejecting traversal and external absolute paths."""
    text = str(raw_output_path or "").strip()
    if not text or "\x00" in text:
        raise ValueError("Invalid outputPath: path must be a non-empty filename inside the exports directory.")
    raw_path = Path(text)
    if ".." in raw_path.parts:
        raise ValueError(
            f"Invalid outputPath {raw_output_path!r}: path traversal ('..') is forbidden; "
            f"files must be written inside {exports_root}."
        )
    exports_root_resolved = exports_root.resolve()
    if raw_path.is_absolute():
        candidate = raw_path.expanduser().resolve()
    else:
        candidate = (exports_root_resolved / raw_path).resolve()
    if not candidate.is_relative_to(exports_root_resolved) or candidate == exports_root_resolved:
        raise ValueError(
            f"Invalid outputPath {raw_output_path!r}: path must stay inside the confined exports directory ({exports_root_resolved})."
        )
    return candidate


class ReviewCheckInput(BaseModel):
    """Structured output check rule for `review_output` (exposes full schema to MCP clients)."""

    source: Literal["dataset", "node"] = Field(
        default="dataset",
        description="Target source type: 'dataset' (default, for ctx.emit datasets) or 'node' (legacy extract nodes).",
    )
    name: str | None = Field(
        default=None,
        description=(
            "Target dataset name (or node slug). Aliases 'dataset' / 'datasetName' / 'node' / 'slug' "
            "are accepted automatically. May be omitted only when the run emitted exactly 1 dataset."
        ),
    )
    minRecords: int = Field(
        default=1,
        ge=0,
        le=10000,
        description="Minimum valid records required (use 0 for no-change incremental runs).",
    )
    maxRecords: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        description="Optional maximum valid records allowed.",
    )
    requiredFields: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Field paths that must be non-empty on every record.",
    )
    uniqueBy: str | None = Field(
        default=None,
        description="Field path that must be non-empty and unique across all records.",
    )
    urlFields: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="Field paths that must be valid absolute http(s) URLs.",
    )
    minTextLengths: dict[str, int] = Field(
        default_factory=dict,
        max_length=10,
        description="Mapping of field path -> minimum stripped text length.",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        if not data.get("name"):
            for key in ("dataset", "datasetName", "dataset_name"):
                val = data.pop(key, None)
                if val is not None and str(val).strip():
                    data["name"] = str(val).strip()
                    data.setdefault("source", "dataset")
                    break
            else:
                for key in ("node", "nodeId", "slug", "stage"):
                    val = data.pop(key, None)
                    if val is not None and str(val).strip():
                        data["name"] = str(val).strip()
                        data.setdefault("source", "node")
                        break
        else:
            for key in ("dataset", "datasetName", "dataset_name", "node", "nodeId", "slug", "stage"):
                data.pop(key, None)
        if not data.get("source"):
            data["source"] = "dataset"
        alias_map = {
            "min_records": "minRecords",
            "max_records": "maxRecords",
            "required_fields": "requiredFields",
            "unique_by": "uniqueBy",
            "url_fields": "urlFields",
            "min_text_lengths": "minTextLengths",
        }
        for old_k, new_k in alias_map.items():
            if old_k in data and new_k not in data:
                data[new_k] = data.pop(old_k)
        return data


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
    if mode == "window_interval":
        if "windows" in cfg and "timeWindows" not in cfg:
            cfg["timeWindows"] = cfg.pop("windows")
        if "daysOfWeek" in cfg and "weekdays" not in cfg:
            cfg["weekdays"] = cfg.pop("daysOfWeek")
    return mode, cfg


_READ_ONLY_LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_READ_ONLY_NET = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
_EXEC_SANDBOXED = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_WRITE_CREATE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
_WRITE_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def create_mcp_server(
    client: ProductHubClient | None = None,
    *,
    export_dir: Path | str | None = None,
) -> MCPServer:
    """Create and configure the Product Hub Code-First MCPServer instance."""
    hub = client or ProductHubClient()
    exports_root = _resolve_exports_root(export_dir)
    dry_runs = _DryRunStore()
    mcp = MCPServer(
        name="product-hub",
        title="Product Hub Dataflow Platform",
        description="Code-First dataflow automation, API probing, shared Python modules, encrypted secret profiles, task execution, scheduling, and Data Center management.",
        instructions=_SERVER_INSTRUCTIONS,
        log_level="WARNING",
    )

    def _tool(*, annotations: ToolAnnotations):
        """Register an MCP tool and surface API/validation errors as actionable ToolError messages."""

        def _decorator(fn):
            @functools.wraps(fn)
            async def _wrapped(*args: Any, **kwargs: Any) -> Any:
                try:
                    return await fn(*args, **kwargs)
                except ToolError:
                    raise
                except (ProductHubApiError, ValidationError, ValueError) as exc:
                    raise ToolError(str(exc)) from exc

            return mcp.tool(annotations=annotations)(_wrapped)

        return _decorator

    # =========================================================================
    # 1. Discovery & Capabilities (7 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_NET)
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

    @_tool(annotations=_READ_ONLY_NET)
    async def recon_browser_page(
        url: str,
        runtimeId: str | None = None,
        proxyProfile: str | None = None,
        waitUntil: Literal["load", "domcontentloaded", "networkidle", "commit"] = "domcontentloaded",
        settleMs: int = 2000,
        headless: bool = True,
    ) -> dict[str, Any]:
        """Read-only rendered browser reconnaissance for JS-rendered, anti-bot, or login-gated pages.

        Opens a short-lived ephemeral managed browser session (read-only storage snapshot, zero profile mutation,
        guaranteed teardown, 45s bounded timeout) and returns sanitized `{finalUrl, title, antiBotHints,
        listCandidates, paginationControls, detailLandmarks, apiCandidates, cookiesCount}` without ever exposing
        raw cookie values or auth headers.
        """
        return await hub.recon_browser_page(
            url,
            runtime_id=runtimeId,
            proxy_profile=proxyProfile,
            wait_until=waitUntil,
            settle_ms=settleMs,
            headless=headless,
        )

    @_tool(annotations=_READ_ONLY_NET)
    async def inspect_browser_dom(
        url: str,
        selector: str | None = None,
        actions: list[dict[str, Any]] | None = None,
        runtimeId: str | None = None,
        proxyProfile: str | None = None,
        headless: bool = True,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Read-only DOM subtree and selector probe in an ephemeral managed browser (with optional click/scroll/wait actions).

        Opens a short-lived ephemeral managed browser session (read-only storage snapshot, guaranteed teardown,
        45s bounded timeout) to verify CSS selectors, list item counts, and pagination DOM before authoring a Code Flow.
        """
        return await hub.inspect_browser_dom(
            url,
            selector=selector,
            actions=actions,
            runtime_id=runtimeId,
            proxy_profile=proxyProfile,
            headless=headless,
            limit=limit,
        )

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_capabilities() -> dict[str, Any]:
        """Discover all configured platform capabilities, masked API secret profiles, shared modules, runtimes, proxies, and output targets in one read-only call.

        Returns strictly sanitized capability summaries (`ai.llm`, `doc.ocr`, `io.database`, `io.file`, `io.cache`, `net.notify`, `net.http_request`),
        encrypted secret profile metadata (`maskedFields` only — NEVER raw secrets), shared Python modules, runtimes, proxies, and output targets.
        Surfaces per-section status/errors on partial failure and fails explicitly if backend is unreachable.
        """
        async def _fetch_section(
            coro: Any,
            fallback: dict[str, Any],
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            try:
                res = await coro
                if isinstance(res, dict):
                    return res, {"status": "ok"}
                return fallback, {"status": "error", "error": "Unexpected non-object response from backend."}
            except Exception as exc:
                logger.debug("list_capabilities section fetch failed: %s", exc)
                return fallback, {"status": "error", "error": str(exc)}

        (
            (runtimes_data, runtimes_status),
            (proxies_data, proxies_status),
            (targets_data, targets_status),
            (secrets_data, secrets_status),
            (modules_data, modules_status),
            (nm_data, nm_status),
        ) = await asyncio.gather(
            _fetch_section(hub.request_json("GET", "/desktop/runtimes"), {"runtimes": []}),
            _fetch_section(hub.request_json("GET", "/desktop/proxies"), {"proxies": []}),
            _fetch_section(hub.request_json("GET", "/desktop/output-targets"), {"targets": []}),
            _fetch_section(hub.list_secret_profiles(), {"secrets": []}),
            _fetch_section(hub.list_shared_modules(), {"modules": []}),
            _fetch_section(hub.list_node_manager_packages(), {"packages": []}),
        )

        section_status: dict[str, dict[str, Any]] = {
            "capabilities": nm_status,
            "secretProfiles": secrets_status,
            "sharedModules": modules_status,
            "runtimes": runtimes_status,
            "proxies": proxies_status,
            "outputTargets": targets_status,
        }
        failed_sections = {k: v.get("error") or "unknown error" for k, v in section_status.items() if v.get("status") != "ok"}
        if len(failed_sections) == len(section_status):
            first_err = next(iter(failed_sections.values()))
            raise ToolError(f"Failed to query Product Hub capabilities (all sections failed): {first_err}")

        capabilities = _extract_node_manager_capabilities(nm_data)

        secret_profiles = [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "description": p.get("description") or "",
                "fieldNames": list(p.get("fieldNames") or []),
                "maskedFields": dict(p.get("maskedFields") or {}),
                "configuredFields": list(p.get("configuredFields") or []),
            }
            for p in (secrets_data.get("secrets") or [])
            if isinstance(p, dict)
        ]

        shared_modules = [
            {
                "name": m.get("name"),
                "description": m.get("description") or "",
                "version": m.get("version"),
                "referencedByCount": len(m.get("referencedBy") or []),
            }
            for m in (modules_data.get("modules") or [])
            if isinstance(m, dict)
        ]

        browser_runtimes = [
            sanitize_runtime_public(r, compact=True)
            for r in (runtimes_data.get("runtimes") or [])
            if isinstance(r, dict)
        ]

        proxies = [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "sourceType": p.get("sourceType") or "static",
                "providerKind": p.get("providerKind") or "",
                "protocol": p.get("protocol"),
                "host": p.get("host"),
                "port": p.get("port"),
                "enabled": bool(p.get("enabled")),
                "isDefault": bool(p.get("isDefault")),
                **(
                    {"poolStatus": p.get("poolStatus")}
                    if p.get("sourceType") == "dynamic_pool" and isinstance(p.get("poolStatus"), dict)
                    else {}
                ),
            }
            for p in (proxies_data.get("proxies") or [])
            if isinstance(p, dict)
        ]

        external_targets = [
            sanitize_output_target_public(t_item, compact=True)
            for t_item in (targets_data.get("targets") or [])
            if isinstance(t_item, dict)
        ]

        response: dict[str, Any] = {
            "ok": len(failed_sections) == 0,
            "sectionStatus": section_status,
            "capabilities": capabilities,
            "secretProfiles": secret_profiles,
            "sharedModules": shared_modules,
            "runtimes": {
                "nonBrowserRuntime": {
                    "id": "rt_none",
                    "name": "无浏览器引擎 (HTTP/Python)",
                    "kind": "none",
                    "alwaysAvailable": True,
                },
                "browserRuntimes": browser_runtimes,
            },
            "proxies": proxies,
            "outputTargets": {
                "builtInTarget": {
                    "id": "local_db",
                    "name": "Data Center SQLite (Built-in)",
                    "kind": "local_db",
                },
                "externalTargets": external_targets,
            },
        }
        if failed_sections:
            response["errors"] = failed_sections
        return response

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_runtimes() -> dict[str, Any]:
        """List configured execution runtimes (sanitized; strips proxy credentials and tokenized CDP endpoints)."""
        data = await hub.request_json("GET", "/desktop/runtimes")
        raw_runtimes = list(data.get("runtimes") or []) if isinstance(data, dict) else []
        sanitized = [
            sanitize_runtime_public(r, compact=False)
            for r in raw_runtimes
            if isinstance(r, dict)
        ]
        return {
            "nonBrowserRuntime": {
                "id": "rt_none",
                "name": "无浏览器引擎 (HTTP/Python)",
                "kind": "none",
                "alwaysAvailable": True,
            },
            "browserRuntimes": sanitized,
        }

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_proxies() -> dict[str, Any]:
        """List configured HTTP/SOCKS proxy profiles."""
        return await hub.request_json("GET", "/desktop/proxies")

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_output_targets() -> dict[str, Any]:
        """List configured Data Center output targets (sanitized; strips webhook URLs/headers and broker credentials)."""
        data = await hub.request_json("GET", "/desktop/output-targets")
        raw_targets = list(data.get("targets") or []) if isinstance(data, dict) else []
        sanitized = [
            sanitize_output_target_public(t_item, compact=False)
            for t_item in raw_targets
            if isinstance(t_item, dict)
        ]
        return {
            "builtInTarget": {
                "id": "local_db",
                "name": "Data Center SQLite (Built-in)",
                "kind": "local_db",
            },
            "externalTargets": sanitized,
        }

    # =========================================================================
    # 2. Shared Modules & Encrypted Secret Profiles (7 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_shared_modules() -> dict[str, Any]:
        """List all saved shared Python modules (`from shared.<name> import ...`) and referencing Code Flows."""
        return await hub.list_shared_modules()

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def get_shared_module(name: str) -> dict[str, Any]:
        """Get full source code, version, and referencing Code Flows for a shared Python module."""
        return await hub.get_shared_module(name)

    @_tool(annotations=_WRITE_IDEMPOTENT)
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

    @_tool(annotations=_DESTRUCTIVE)
    async def delete_shared_module(name: str, force: bool = False) -> dict[str, Any]:
        """Delete a shared Python module from Product Hub (returns 409 if still referenced unless force=True)."""
        return await hub.delete_shared_module(name, force=force)

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_secret_profiles() -> dict[str, Any]:
        """List saved encrypted API credential profiles (masked previews ONLY; raw secret values are NEVER returned)."""
        return await hub.list_secret_profiles()

    @_tool(annotations=_WRITE_IDEMPOTENT)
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

    @_tool(annotations=_DESTRUCTIVE)
    async def delete_secret_profile(nameOrId: str) -> dict[str, Any]:
        """Delete a saved secret profile by name or ID."""
        return await hub.delete_secret_profile(nameOrId)

    # =========================================================================
    # 3. Code Flows & Snapshots (8 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_workflows() -> dict[str, Any]:
        """List all saved Code Flows (and any legacy rules) in 流程管理."""
        return await hub.request_json("GET", "/desktop/rules")

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def get_workflow(ruleId: str) -> dict[str, Any]:
        """Fetch a single saved flow rule by ID, including full Code Flow source/contract and metadata."""
        return await hub.request_json("GET", f"/desktop/rules/{ruleId}")

    @_tool(annotations=_WRITE_CREATE)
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
        browserMode: Literal["none", "managed"] = "none",
        runtimeId: str | None = None,
        browserCdpEnabled: bool = False,
    ) -> dict[str, Any]:
        """Create and persist a first-class Code Flow (`flowKind='code'`, subprocess-isolated, `ctx.*` SDK).

        Entry code must define `def run(ctx):` (or `async def run(ctx):`).
        Set `browserMode='managed'` (and optional `runtimeId` such as `rt_cloakbrowser`, `rt_local_chrome`,
        `rt_local_edge`, or `rt_extension_bridge`) to enable `ctx.browser.*` managed browser automation.
        Set `browserCdpEnabled=True` only when raw Playwright CDP (`ctx.browser.playwright()`) is needed on
        host-launched Chromium/CloakBrowser runtimes.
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
            "browserMode": browserMode,
            "browserCdpEnabled": bool(browserCdpEnabled),
        }
        effective_rt = "rt_none" if browserMode == "none" else runtimeId
        saved = await hub.request_json(
            "POST",
            "/desktop/rules",
            json_body={"workflow": wf_payload, "runtimeId": effective_rt, "expectedVersion": 0},
        )
        return {
            "ok": True,
            "rule": saved,
            "flowKind": "code",
            "browserMode": browserMode,
            "runtimeId": saved.get("runtimeId"),
            "requiresBrowser": browserMode == "managed",
        }

    @_tool(annotations=_WRITE_IDEMPOTENT)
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
        browserMode: Literal["none", "managed"] | None = None,
        runtimeId: str | None = None,
        browserCdpEnabled: bool | None = None,
    ) -> dict[str, Any]:
        """Update an existing Code Flow (creating an immutable snapshot). Partial update preserves omitted fields including browserMode, runtimeId, and browserCdpEnabled."""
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
                "browserCdpEnabled": False,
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

        eff_browser_mode = browserMode if browserMode is not None else str(cur_wf.get("browserMode") or "none")
        if browserCdpEnabled is not None:
            eff_cdp = bool(browserCdpEnabled)
        elif eff_browser_mode == "none":
            eff_cdp = False
        else:
            eff_cdp = bool(cur_wf.get("browserCdpEnabled", False))

        cur_wf["id"] = ruleId
        cur_wf["kind"] = "code_flow"
        cur_wf["browserMode"] = eff_browser_mode
        cur_wf["browserCdpEnabled"] = eff_cdp

        if eff_browser_mode == "none":
            eff_rt_id: str | None = "rt_none"
        elif runtimeId is not None:
            eff_rt_id = runtimeId
        else:
            existing_rt = existing_rule.get("runtimeId")
            eff_rt_id = existing_rt if (existing_rt and existing_rt != "rt_none") else None

        body: dict[str, Any] = {"workflow": cur_wf, "runtimeId": eff_rt_id}
        eff_ver = expectedVersion if expectedVersion is not None else existing_rule.get("version")
        if eff_ver is not None:
            body["expectedVersion"] = eff_ver
        saved = await hub.request_json("PUT", f"/desktop/rules/{ruleId}", json_body=body)
        return {
            "ok": True,
            "rule": saved,
            "flowKind": "code",
            "browserMode": eff_browser_mode,
            "runtimeId": saved.get("runtimeId"),
            "requiresBrowser": eff_browser_mode == "managed",
        }

    @_tool(annotations=_EXEC_SANDBOXED)
    async def dry_run_code_flow(
        ruleId: str | None = None,
        workflow: dict[str, Any] | None = None,
        inputs: dict[str, Any] | None = None,
        timeoutSeconds: float | None = 300.0,
        browserMode: Literal["none", "managed"] | None = None,
        runtimeId: str | None = None,
        browserCdpEnabled: bool | None = None,
        headless: bool | None = None,
    ) -> dict[str, Any]:
        """Dry-run a Code Flow in an isolated subprocess with zero real DB/KV/checkpoint/dedupe side effects.

        Provide either `ruleId` (saved Code Flow) or inline `workflow` dict (`kind: 'code_flow'`).
        For managed-browser Code Flows, runs in an ephemeral browser profile (read-only storage snapshot for
        saved rules, clean profile for unsaved inline drafts) with `wait_for_human` auto-skipped.
        Note: inline unsaved dry-runs cannot access stored encrypted secret profiles or `rt_extension_bridge`;
        save the rule first to dry-run secret-backed or extension-bridge flows.
        Caches results for follow-up `inspect_step` and `review_output` calls.
        """
        eff_timeout = float(timeoutSeconds) if timeoutSeconds is not None else 300.0
        if workflow is not None:
            if not isinstance(workflow, dict) or str(workflow.get("kind") or "").strip() != "code_flow":
                return {
                    "ok": False,
                    "flowKind": str(workflow.get("kind") or "graph") if isinstance(workflow, dict) else "unknown",
                    "error": "Inline dry_run_code_flow requires a Code Flow workflow with kind='code_flow'.",
                }
            eff_wf = dict(workflow)
            if browserMode is not None:
                eff_wf["browserMode"] = browserMode
                if browserMode == "none" and browserCdpEnabled is None:
                    eff_wf["browserCdpEnabled"] = False
            if browserCdpEnabled is not None:
                eff_wf["browserCdpEnabled"] = bool(browserCdpEnabled)
            result = await hub.dry_run_inline_code_flow(
                eff_wf,
                inputs=inputs or {},
                timeout_seconds=eff_timeout,
                runtime_id=runtimeId,
                headless=headless,
            )
        elif ruleId:
            rule = await hub.request_json("GET", f"/desktop/rules/{ruleId}")
            rule_wf = rule.get("workflow") if isinstance(rule, dict) else None
            flow_kind = str(
                rule.get("flowKind")
                or ("code" if isinstance(rule_wf, dict) and rule_wf.get("kind") == "code_flow" else "graph")
            )
            if flow_kind != "code":
                return {
                    "ok": False,
                    "ruleId": ruleId,
                    "flowKind": flow_kind,
                    "error": (
                        f"Rule '{ruleId}' is a legacy graph flow (flowKind={flow_kind!r}), not a Code Flow. "
                        "Migrate it to a Code Flow before calling dry_run_code_flow."
                    ),
                }
            result = await hub.dry_run_rule(
                ruleId,
                inputs=inputs or {},
                timeout_seconds=eff_timeout,
                runtime_id=runtimeId,
                headless=headless,
                browser_mode=browserMode,
                browser_cdp_enabled=browserCdpEnabled,
            )
        else:
            return {"ok": False, "error": "Provide either ruleId or workflow."}

        run_id = str(result.get("runId") or f"dry_{uuid.uuid4().hex[:12]}")
        result["runId"] = run_id
        dry_runs.put(run_id, result)
        stages = result.get("stages") or result.get("traces") or []
        dataset_counts = result.get("datasetCounts") if isinstance(result.get("datasetCounts"), dict) else None
        return {
            "ok": result.get("status") == "completed",
            "runId": run_id,
            "ruleId": result.get("ruleId") or ruleId,
            "flowKind": "code",
            "status": result.get("status"),
            "durationMs": result.get("durationMs"),
            "totalRows": result.get("totalRows"),
            "error": result.get("error"),
            "result": sample_value(result.get("result")),
            "stages": stages,
            "steps": [_summarize_trace(s) for s in stages],
            "datasets": _summarize_datasets(result.get("datasets"), dataset_counts),
            "datasetCounts": dataset_counts or {},
            "outputSamples": output_samples(result),
            "logs": (result.get("logs") or [])[-50:],
            "httpStats": result.get("httpStats") or {},
            "dryRun": True,
        }

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_flow_snapshots(ruleId: str) -> dict[str, Any]:
        """List immutable saved version snapshots for a Code Flow."""
        return await hub.list_flow_snapshots(ruleId)

    @_tool(annotations=_WRITE_IDEMPOTENT)
    async def rollback_flow_snapshot(ruleId: str, version: int) -> dict[str, Any]:
        """Roll back a Code Flow to a previous immutable snapshot version (creates a new version)."""
        rolled = await hub.rollback_flow_snapshot(ruleId, version)
        return {"ok": True, "rule": rolled, "rolledBackToVersion": int(version)}

    @_tool(annotations=_DESTRUCTIVE)
    async def delete_workflow(ruleId: str) -> dict[str, Any]:
        """Delete a flow rule from 流程管理."""
        return await hub.request_json("DELETE", f"/desktop/rules/{ruleId}")

    # =========================================================================
    # 4. Dry-Run & Stage Verification (2 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def inspect_step(runId: str, nodeIdOrSlug: str) -> dict[str, Any]:
        """Inspect the full stage/step trace, metrics, datasets, redacted logs, duration, and error of a specific stage in a run."""
        run = dry_runs.get(runId)
        if run is None:
            try:
                run = await hub.request_json("GET", f"/desktop/tasks/{runId}")
            except ProductHubApiError as exc:
                if exc.status_code == 404:
                    return {"found": False, "error": f"Run {runId!r} not found in dry-run cache or Task Center."}
                raise ToolError(str(exc)) from exc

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
                "error": f"Stage/step {nodeIdOrSlug!r} not found. Available stages: {available}",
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

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def review_output(
        runId: str,
        decision: Literal["accept", "repair"],
        reason: str,
        checks: list[ReviewCheckInput] | None = None,
        expectsData: bool = True,
    ) -> dict[str, Any]:
        """Run structured quality checks on a dry_run_code_flow or Task Center runId using flow_kit.quality.review_output.

        Each item in `checks` specifies:
        - `source`: "dataset" (default) or "node"
        - `name`: dataset name (or alias `dataset`/`datasetName`; auto-inferred when run emitted exactly 1 dataset)
        - `minRecords` (>= 0, default 1), optional `maxRecords`, `requiredFields`, `uniqueBy`, `urlFields`, `minTextLengths`.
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
                    "traces": task.get("stages") or task.get("traces") or [],
                    "datasets": datasets,
                }
            except ProductHubApiError as exc:
                if exc.status_code == 404:
                    return {
                        "ok": False,
                        "status": "needs_repair",
                        "error": f"Run {runId!r} not found. Run dry_run_code_flow or run_workflow_task first.",
                    }
                raise ToolError(str(exc)) from exc

        available_datasets = list((run.get("datasets") or {}).keys())
        parsed_checks: list[OutputCheck] = []
        for idx, item in enumerate(checks or []):
            check_in = item if isinstance(item, ReviewCheckInput) else ReviewCheckInput.model_validate(item)
            resolved_name = (check_in.name or "").strip()
            if not resolved_name:
                if check_in.source == "dataset" and len(available_datasets) == 1:
                    resolved_name = available_datasets[0]
                else:
                    raise ToolError(
                        f"checks[{idx}] is missing required field 'name' (dataset name). "
                        f"Available datasets in run {runId!r}: {available_datasets}. "
                        f"Pass {{\"source\": \"dataset\", \"name\": \"<datasetName>\", \"minRecords\": 1, \"requiredFields\": [...]}}."
                    )
            parsed_checks.append(
                OutputCheck(
                    source=check_in.source,
                    name=resolved_name,
                    minRecords=check_in.minRecords,
                    maxRecords=check_in.maxRecords,
                    requiredFields=check_in.requiredFields,
                    uniqueBy=check_in.uniqueBy,
                    urlFields=check_in.urlFields,
                    minTextLengths=check_in.minTextLengths,
                )
            )
        review = OutputReview(
            runId=runId,
            decision=decision,
            reason=reason,
            checks=parsed_checks,
        )
        return evaluate_output_review(review, run, expects_data=expectsData)

    # =========================================================================
    # 5. Task Center (4 tools)
    # =========================================================================

    @_tool(annotations=_EXEC_SANDBOXED)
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
        """Submit a flow for persistent execution in 任务中心 (writes to Data Center & persistent cache).

        Supports passing runtime `inputs` (e.g. {'syncMode': 'full'} or {'syncMode': 'incremental'}).
        When waitForCompletion=True (default), waits until the task finishes and returns final status,
        stages, datasets summary, and Data Center record count for this runId.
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
        dataset_counts = detail.get("datasetCounts") if isinstance(detail.get("datasetCounts"), dict) else None
        return {
            "ok": detail.get("status") == "completed",
            "runId": run_id,
            "status": detail.get("status"),
            "ruleId": detail.get("ruleId"),
            "ruleName": detail.get("ruleName"),
            "flowKind": detail.get("flowKind") or "code",
            "runtimeId": detail.get("runtimeId"),
            "durationMs": detail.get("durationMs"),
            "totalRows": detail.get("totalRows"),
            "errorMessage": detail.get("errorMessage"),
            "datasets": _summarize_datasets(detail.get("datasets"), dataset_counts),
            "datasetCounts": dataset_counts or {},
            "stages": detail.get("stages") or [],
            "steps": [_summarize_trace(tr) for tr in (detail.get("traces") or [])],
            "logs": (detail.get("logs") or [])[-50:],
            "diagnostics": detail.get("diagnostics") or {},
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

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_tasks(
        page: int = 1,
        pageSize: int = 20,
        q: str = "",
        status: Literal["queued", "running", "pausing", "paused", "completed", "failed", "stopped"] | None = None,
        ruleId: str | None = None,
    ) -> dict[str, Any]:
        """List tasks in 任务中心 with optional search query, status, and ruleId filters."""
        return await hub.list_tasks(
            page=page,
            page_size=pageSize,
            q=q,
            status=status,
            rule_id=ruleId,
        )

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def get_task(runId: str) -> dict[str, Any]:
        """Get detailed status, stages, traces, and dataset summary for a Task Center run."""
        detail = await hub.request_json("GET", f"/desktop/tasks/{runId}")
        dataset_counts = detail.get("datasetCounts") if isinstance(detail.get("datasetCounts"), dict) else None
        return {
            "runId": detail.get("runId"),
            "ruleId": detail.get("ruleId"),
            "ruleName": detail.get("ruleName"),
            "flowKind": detail.get("flowKind") or "code",
            "runtimeId": detail.get("runtimeId"),
            "runtimeName": detail.get("runtimeName"),
            "status": detail.get("status"),
            "startedAt": detail.get("startedAt"),
            "finishedAt": detail.get("finishedAt"),
            "durationMs": detail.get("durationMs"),
            "totalRows": detail.get("totalRows"),
            "errorMessage": detail.get("errorMessage"),
            "datasets": _summarize_datasets(detail.get("datasets"), dataset_counts),
            "datasetCounts": dataset_counts or {},
            "stages": detail.get("stages") or [],
            "steps": [_summarize_trace(tr) for tr in (detail.get("traces") or [])],
            "logs": (detail.get("logs") or [])[-50:],
            "diagnostics": detail.get("diagnostics") or {},
        }

    @_tool(annotations=_WRITE_IDEMPOTENT)
    async def stop_task(runId: str) -> dict[str, Any]:
        """Stop/cancel a queued or running task in 任务中心."""
        return await hub.request_json("POST", f"/desktop/tasks/{runId}/stop")

    # =========================================================================
    # 6. Scheduler (7 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def preview_schedule(
        mode: Literal["once", "interval", "window_interval", "cron", "daily", "weekly"],
        config: dict[str, Any],
        timezone: str = "local",
        count: int = Field(default=5, ge=1, le=100, description="Number of upcoming triggers to preview (1-100)."),
    ) -> dict[str, Any]:
        """Preview the next upcoming trigger timestamps (1-100) for a schedule configuration.

        Supports standard 5-field Unix cron and ';'-separated multi-branch cron expressions
        (e.g. '30 9 * * 1-5; 0 15 * * 1-5'), plus multi-window `window_interval` configs.
        """
        norm_mode, norm_cfg = _normalize_schedule_args(mode, config)
        return await hub.request_json(
            "POST",
            "/desktop/schedules/preview",
            json_body={"mode": norm_mode, "config": norm_cfg, "timezone": timezone, "count": count},
        )

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def list_schedules() -> dict[str, Any]:
        """List all scheduled tasks in 计划任务."""
        return await hub.request_json("GET", "/desktop/schedules")

    @_tool(annotations=_WRITE_CREATE)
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

    @_tool(annotations=_WRITE_IDEMPOTENT)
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

    @_tool(annotations=_WRITE_IDEMPOTENT)
    async def toggle_schedule(scheduleId: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a schedule in 计划任务."""
        return await hub.request_json(
            "PATCH",
            f"/desktop/schedules/{scheduleId}/enabled",
            json_body={"enabled": enabled},
        )

    @_tool(annotations=_EXEC_SANDBOXED)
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

    @_tool(annotations=_DESTRUCTIVE)
    async def delete_schedule(scheduleId: str) -> dict[str, Any]:
        """Delete a schedule from 计划任务."""
        return await hub.request_json("DELETE", f"/desktop/schedules/{scheduleId}")

    # =========================================================================
    # 7. Data Center (5 tools)
    # =========================================================================

    @_tool(annotations=_READ_ONLY_LOCAL)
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

    @_tool(annotations=_READ_ONLY_LOCAL)
    async def get_data_record(recordId: str) -> dict[str, Any]:
        """Fetch a single Data Center record (full payload and delivery status) by ID."""
        return await hub.request_json("GET", f"/desktop/data/records/{recordId}")

    @_tool(annotations=_WRITE_CREATE)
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

        If `outputPath` is provided, writes the exported bytes strictly inside the server exports directory
        (`<data_dir>/exports`, using a sanitized relative filename or path inside that directory — path traversal
        and external absolute paths are rejected) and returns path + byteSize.
        Otherwise returns UTF-8 text content (truncated at 64 KB) for json/jsonl/csv.
        """
        target: Path | None = None
        if outputPath is not None and str(outputPath).strip():
            try:
                target = _resolve_confined_export_path(outputPath, exports_root)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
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
        if target is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw_bytes)
            result["outputPath"] = str(target)
        elif format == "xlsx":
            result["note"] = f"Binary XLSX returned; pass a relative outputPath (saved under {exports_root}) to write to disk."
        else:
            text = raw_bytes.decode("utf-8", errors="replace")
            max_chars = 65536
            result["content"] = text[:max_chars]
            result["truncated"] = len(text) > max_chars
        return result

    @_tool(annotations=_DESTRUCTIVE)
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
        """Delete matching records from 数据中心 (and optionally purge their linked dedup keys)."""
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

    @_tool(annotations=_EXEC_SANDBOXED)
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
