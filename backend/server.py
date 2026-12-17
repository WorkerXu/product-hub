"""Standalone Product Hub Web backend service.

Derived from GeeFox Desktop backend (`geefox-desktop/backend/server.py`,
Copyright (c) 2026 Yansong Zhu) under the GeeFox Dual License (Non-Commercial Source License v1.0).
Modified 2026-12-09 for Product Hub:
- Removed Electron sidecar coupling, desktop auto-updater, and built-in LLM Agent chat proxy;
- Decoupled browser requirement for `browserMode: "none"` and non-browser workflows;
- Added non-browser HTTP/API probe endpoint (`POST /desktop/probe/http`);
- Added SSE change notification stream (`GET /desktop/events`) and revision counter (`GET /desktop/revision`).
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import csv
from datetime import datetime
import io
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable, Literal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
import uuid

APP_ROOT = Path(__file__).resolve().parents[1]
for src_dir in (
    APP_ROOT,
    APP_ROOT / "actuator" / "src",
    APP_ROOT / "flow_kit",
    APP_ROOT / "mcp-server",
):
    if src_dir.exists() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, ValidationError
from sse_starlette.sse import EventSourceResponse
import uvicorn

from backend.cloakbrowser_installer import CloakBrowserInstaller
from backend.code_flow_runner import CodeFlowRunner
from backend.code_flow_schema import (
    is_code_flow_workflow,
    is_managed_browser_code_flow,
    normalize_code_flow_workflow,
    validate_code_flow_inputs,
)
from backend.code_flow_security import (
    SecretRedactor,
    collect_secret_values_from_inputs,
    find_redacted_secret_inputs,
    is_masked_placeholder,
    is_sensitive_key,
)
from backend.db_adapter import DatabaseAdapter
from backend.dynamic_proxy_pool import (
    DynamicProxyPoolManager,
    format_endpoint_key,
    register_proxy_secrets,
    sanitize_proxy_error,
)
from backend.events import ChangeBroadcaster
from backend.extension_bridge import ExtensionBridgeHub, _resolve_wake_lang
from backend.http_probe import HttpProbeRequest, probe_http_endpoint
from backend.plugin_routes import create_plugin_router
from backend.review_auth import INTERNAL_MCP_SCOPE_KEY, ReviewAuth, ensure_csrf_token
from backend.product_intel_routes import create_product_intel_router
from backend.ws_session_auth import (
    is_same_origin,
    parse_cookie_value,
)
from product_hub_mcp.client import ProductHubClient
from product_hub_mcp.server import create_mcp_server
from product_intel.service import ProductIntelService
from backend.runtime_providers import (
    DesktopBrowserPool,
    DesktopChromiumProvider,
    bind_desktop_runtime_hook,
    cleanup_stale_ephemeral_profiles,
    create_provider_from_profile,
)
from backend.scheduler import (
    DesktopScheduler,
    _parse_dt,
    _resolve_tz,
    _to_utc_iso,
    compute_next_run,
    compute_preview_runs,
    normalize_schedule_config,
)
from backend.store import (
    DesktopStore,
    MAX_TASK_PARALLELISM,
    RuleVersionConflictError,
    SecretProfileConflictError,
    SharedModuleInUseError,
    normalize_dynamic_pool_config,
    normalize_proxy_source_type,
)
from backend.task_queue import DesktopTaskQueue, TaskExecution, own_task_queue
from geefox_actuator.browser.fingerprint import reset_profile_seed
from geefox_actuator.browser.geoip import GeoIpDbManager
from geefox_actuator.browser.provider import NoBrowserProvider
from geefox_actuator.browser.proxy import (
    ProxyResolverContext,
    ProxySpec,
    normalize_proxy_protocol,
    parse_proxy_url,
    test_proxy_egress,
)
from geefox_actuator.browser.session import BrowserSession, sanitize_http_headers
from geefox_actuator.engine.compiler import workflow_requires_browser
from geefox_actuator.engine.debug import sample_value
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.engine.nodes.cache_nodes import delete_cache_refs, derive_cache_refs_from_workflow
from geefox_actuator.engine.nodes.cloak_nodes import ensure_cloak_engine
from geefox_actuator.engine.output_sinks import OutputEmitContext, deliver_to_profile, test_output_target
from geefox_actuator.models.events import ActuatorEvent, StepTrace, utc_now_iso
from geefox_actuator.models.ir import GFlowWorkflow
from geefox_actuator.node_packages import NodeRegistry, validate_output
from geefox_actuator.protocol import get_node_spec_map
from geefox_actuator.server.app import create_actuator_app
from geefox_actuator.server.sessions import SessionActivity, SessionHub

log = logging.getLogger(__name__)
_DEFAULT_DRY_RUN_TIMEOUT_SEC = 300.0
_PREVIEW_SESSION_ID_RE = re.compile(r"^dry_[a-zA-Z0-9_-]{8,48}$")
_BROWSER_RECON_TIMEOUT_SEC = 45.0


def _sanitize_recon_url(raw_url: str | None) -> str:
    """Strip userinfo and redact sensitive query parameter values (tokens/keys/secrets)."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text[:500]
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.split("@", 1)[1]
    if parsed.query:
        safe_pairs: list[tuple[str, str]] = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=True):
            if is_sensitive_key(k) or len(v) >= 48:
                safe_pairs.append((k, "***"))
            else:
                safe_pairs.append((k, v[:120]))
        query = urlencode(safe_pairs, doseq=True)
    else:
        query = ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))


def _redact_recon_obj(val: Any, *, depth: int = 4) -> Any:
    if depth <= 0:
        if isinstance(val, dict):
            return {"_keys": [str(k) for k in list(val.keys())[:15]]}
        if isinstance(val, list):
            return f"[list:{len(val)}]"
        return str(val)[:200] if val is not None else None
    if val is None or isinstance(val, (int, float, bool)):
        return val
    if isinstance(val, str):
        return val[:300]
    if isinstance(val, list):
        return [_redact_recon_obj(item, depth=depth - 1) for item in val[:10]]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for raw_k, raw_v in list(val.items())[:25]:
            k = str(raw_k)
            if is_sensitive_key(k):
                out[k] = "***"
            else:
                out[k] = _redact_recon_obj(raw_v, depth=depth - 1)
        return out
    return str(val)[:200]


def resolve_code_flow_runtime(
    store: DesktopStore,
    workflow: dict[str, Any],
    *,
    explicit_runtime_id: str | None = None,
    rule_runtime_id: str | None = None,
) -> dict[str, Any]:
    """Resolve effective runtime for a Code Flow (`none` -> `rt_none`, `managed` -> browser runtime)."""
    if not is_managed_browser_code_flow(workflow):
        return store.get_runtime("rt_none")
    if explicit_runtime_id and explicit_runtime_id != "rt_none":
        rt = store.get_runtime(explicit_runtime_id)
    elif rule_runtime_id and rule_runtime_id != "rt_none":
        try:
            rt = store.get_runtime(rule_runtime_id)
        except KeyError:
            rt = store.get_runtime(None)
    else:
        rt = store.get_runtime(None)
    if not rt or rt.get("id") == "rt_none":
        raise ValueError("托管浏览器模式需要有效的浏览器运行环境，但未找到可用环境。")
    if bool(workflow.get("browserCdpEnabled")):
        if rt.get("kind") == "extension-bridge" or rt.get("connectionMode") == "connect":
            raise ValueError(
                "原生 Playwright CDP 逃生舱（browserCdpEnabled=true）不支持 Product Hub 插件连接或外部 CDP 连接模式。"
            )
    return rt


class RuleSaveRequest(BaseModel):
    workflow: dict[str, Any]
    runtimeId: str | None = None
    expectedVersion: int | None = Field(default=None, ge=0)


class TaskTriggerRequest(BaseModel):
    ruleId: str
    runtimeId: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    headless: bool | None = None
    proxyMode: Literal["inherit", "default", "profile", "direct"] = "inherit"
    proxyId: str | None = None
    dryRun: bool = False


class SecretProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    fields: dict[str, Any] = Field(default_factory=dict)
    createOnly: bool = True


class SecretProfileUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)
    deleteFields: list[str] = Field(default_factory=list)


class SharedModuleUpsertRequest(BaseModel):
    description: str | None = None
    code: str
    expectedVersion: int | None = Field(default=None, ge=0)


class RuleDryRunRequest(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    timeoutSeconds: float | None = Field(default=None, ge=1, le=86400)
    runtimeId: str | None = None
    headless: bool | None = None
    browserMode: Literal["none", "managed"] | None = None
    browserCdpEnabled: bool | None = None
    previewSessionId: str | None = None
    autoSkipHuman: bool | None = None


class InlineCodeFlowDryRunRequest(BaseModel):
    workflow: dict[str, Any]
    inputs: dict[str, Any] = Field(default_factory=dict)
    timeoutSeconds: float | None = Field(default=None, ge=1, le=86400)
    runtimeId: str | None = None
    headless: bool | None = None
    previewSessionId: str | None = None
    autoSkipHuman: bool | None = None


class BrowserReconRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    runtimeId: str | None = None
    proxyProfile: str | None = None
    waitUntil: Literal["load", "domcontentloaded", "networkidle", "commit"] = "domcontentloaded"
    settleMs: int = Field(default=2000, ge=0, le=15000)
    headless: bool = True


class BrowserInspectAction(BaseModel):
    actionType: Literal[
        "click",
        "fill",
        "press",
        "hover",
        "scrollBottom",
        "goto",
        "goBack",
        "removeOverlay",
        "waitFor",
    ] = "click"
    strategy: str = "css"
    selector: str = ""
    roleName: str = ""
    hasText: str = ""
    text: str = ""
    pressEnter: bool = False
    url: str = ""
    waitMs: int = Field(default=1000, ge=0, le=15000)
    frameChain: list[str] = Field(default_factory=list)


class BrowserInspectRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)
    selector: str | None = None
    actions: list[BrowserInspectAction] = Field(default_factory=list, max_length=10)
    runtimeId: str | None = None
    proxyProfile: str | None = None
    headless: bool = True
    limit: int = Field(default=10, ge=1, le=50)


class RuntimeUpdateRequest(BaseModel):
    connectionMode: Literal["launch", "local-cdp", "connect"] | None = None
    executablePath: str | None = None
    cdpEndpoint: str | None = None
    userDataDir: str | None = None
    tabIsolation: str | None = None
    headless: bool | None = None
    proxyUrl: str | None = None
    fingerprintConfig: dict[str, Any] | None = None
    extensionConfig: dict[str, Any] | None = None


class RuntimeProbeRequest(BaseModel):
    liveLaunch: bool = False


class ExtensionPairRequest(BaseModel):
    targetBrowser: Literal["auto", "chrome", "edge"] | None = None
    profileDirectory: str | None = None
    executablePath: str | None = None
    runtimeId: str | None = None
    lang: str | None = None


class ExtensionDisconnectRequest(BaseModel):
    closeOwned: bool = False


class SchedulerSettingsPatch(BaseModel):
    recurringMisfirePolicy: Literal["skip", "run_once_if_within", "ask"] | None = None
    misfireGraceMinutes: int | None = Field(default=None, strict=True, ge=0, le=10080)
    detectSleepWakeMisfire: bool | None = None
    startupCatchupDelaySec: int | None = Field(default=None, strict=True, ge=0, le=300)


class TaskSettingsRequest(BaseModel):
    maxParallel: int | None = Field(default=None, strict=True, ge=1, le=MAX_TASK_PARALLELISM)
    captureStepScreenshots: bool | None = None
    schedulerSettings: SchedulerSettingsPatch | None = None


class MissedScheduleActionRequest(BaseModel):
    scheduleIds: list[str] | None = None


class AgentThreadSaveRequest(BaseModel):
    title: str = "新对话"
    messages: list[dict[str, Any]] = Field(default_factory=list)
    lastStatus: str = "idle"
    preview: str = ""


class SchedulePreviewRequest(BaseModel):
    mode: str
    config: dict[str, Any] = Field(default_factory=dict)
    timezone: str = "local"
    count: int = Field(default=5, ge=1, le=100)


class ScheduleUpsertRequest(BaseModel):
    name: str | None = None
    ruleId: str
    workflow: dict[str, Any] | None = None
    enabled: bool = True
    mode: str
    config: dict[str, Any] = Field(default_factory=dict)
    timezone: str = "local"
    runtimeId: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    headless: bool | None = None
    overlapPolicy: Literal["skip", "queue"] = "skip"
    misfirePolicy: Literal["skip", "run_once_if_within", "ask"] = "skip"
    misfireGraceSec: int = Field(default=1800, ge=0, le=86400)
    proxyMode: Literal["inherit", "default", "profile", "direct"] = "inherit"
    proxyId: str | None = None
    createdBy: str = "user"
    idempotencyKey: str | None = Field(default=None, max_length=191)


class ProxySaveRequest(BaseModel):
    name: str = ""
    sourceType: Literal["static", "dynamic_pool"] = "static"
    providerKind: Literal["", "kdl_dps", "generic_http_api"] = ""
    protocol: Literal["http", "https", "socks5", "socks5h", "socks4"] | None = None
    host: str = Field(default="", max_length=240)
    port: int = Field(default=0, ge=0, le=65535)
    username: str = ""
    password: str | None = None
    clearPassword: bool = False
    bypass: str = ""
    groupName: str = ""
    enabled: bool = True
    isDefault: bool = False
    poolConfig: dict[str, Any] = Field(default_factory=dict)
    providerSecrets: dict[str, Any] = Field(default_factory=dict)
    clearProviderSecrets: list[str] = Field(default_factory=list)


class ProxyUpdateRequest(BaseModel):
    name: str | None = None
    sourceType: Literal["static", "dynamic_pool"] | None = None
    providerKind: Literal["", "kdl_dps", "generic_http_api"] | None = None
    protocol: Literal["http", "https", "socks5", "socks5h", "socks4"] | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=0, le=65535)
    username: str | None = None
    password: str | None = None
    clearPassword: bool = False
    bypass: str | None = None
    groupName: str | None = None
    enabled: bool | None = None
    isDefault: bool | None = None
    poolConfig: dict[str, Any] | None = None
    providerSecrets: dict[str, Any] | None = None
    clearProviderSecrets: list[str] | None = None


class ProxyImportRequest(BaseModel):
    text: str = Field(min_length=1)
    defaultProtocol: Literal["http", "https", "socks5", "socks5h", "socks4"] = "http"
    groupName: str = ""
    enabled: bool = True


class ProxyTestRequest(BaseModel):
    proxyId: str | None = None
    rawLine: str | None = None
    sourceType: Literal["static", "dynamic_pool"] | None = None
    providerKind: Literal["", "kdl_dps", "generic_http_api"] = ""
    protocol: Literal["http", "https", "socks5", "socks5h", "socks4"] | None = None
    host: str = ""
    port: int = 0
    username: str = ""
    password: str | None = None
    clearPassword: bool = False
    bypass: str = ""
    poolConfig: dict[str, Any] = Field(default_factory=dict)
    providerSecrets: dict[str, Any] = Field(default_factory=dict)
    clearProviderSecrets: list[str] = Field(default_factory=list)


class ProxyBatchIdsRequest(BaseModel):
    ids: list[str] = Field(min_length=1)


class ProxyBatchEnabledRequest(ProxyBatchIdsRequest):
    enabled: bool


class ScheduleEnabledRequest(BaseModel):
    enabled: bool


class StorageConfigRequest(BaseModel):
    engine: Literal["sqlite", "mysql", "postgresql"]
    host: str = "127.0.0.1"
    port: int = 3306
    database: str = "geefox"
    username: str = ""
    password: str | None = None
    clearPassword: bool = False
    ssl: bool = False
    tablePrefix: str = ""
    migrateData: bool = True


class OutputTargetSaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=240)
    kind: Literal["kafka", "rabbitmq", "redis_stream", "webhook"]
    config: dict[str, Any] = Field(default_factory=dict)
    isDefault: bool = False


class OutputTargetUpdateRequest(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    isDefault: bool | None = None


class OutputTargetTestRequest(BaseModel):
    kind: Literal["kafka", "rabbitmq", "redis_stream", "webhook"]
    targetId: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class DataRecordsFilterPayload(BaseModel):
    ids: list[str] | None = None
    query: str = ""
    ruleId: str | None = None
    datasetName: str | None = None
    runId: str | None = None
    triggerSource: str | None = None
    hasDeliveryError: bool | None = None
    dateFrom: str | None = None
    dateTo: str | None = None


class DataRecordsDeleteRequest(DataRecordsFilterPayload):
    deleteCache: bool = True


class DataRecordsExportRequest(DataRecordsFilterPayload):
    format: Literal["xlsx", "csv", "json", "jsonl"] = "xlsx"


class DataRecordsRedeliverRequest(DataRecordsFilterPayload):
    targetId: str
    overrides: dict[str, Any] = Field(default_factory=dict)
    deliveryMode: Literal["per_record", "batch"] = "per_record"
    wrapEnvelope: bool = True


_ILLEGAL_XLSX_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_ILLEGAL_SHEET_TITLE_RE = re.compile(r"[\[\]:*?/\\]")


def _sanitize_excel_sheet_title(raw_name: str, used_lower: set[str]) -> str:
    cleaned = _ILLEGAL_XLSX_RE.sub("", str(raw_name or ""))
    cleaned = _ILLEGAL_SHEET_TITLE_RE.sub("_", cleaned).strip(" '")
    base = (cleaned or "数据表")[:31].rstrip(" '") or "数据表"
    candidate = base
    idx = 2
    while candidate.lower() in used_lower:
        suffix = f"_{idx}"
        prefix = base[: max(1, 31 - len(suffix))].rstrip(" '") or "sheet"
        candidate = f"{prefix}{suffix}"
        idx += 1
    used_lower.add(candidate.lower())
    return candidate


def _build_tabular_columns(rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    payload_cols: list[str] = []
    seen_cols: set[str] = set()
    has_scalar = False
    for r in rows:
        p = r.get("payload")
        if isinstance(p, dict):
            for k in p.keys():
                ks = str(k)
                if ks not in seen_cols:
                    seen_cols.add(ks)
                    payload_cols.append(ks)
        else:
            has_scalar = True
    if has_scalar and "value" not in seen_cols:
        payload_cols.append("value")
        seen_cols.add("value")
    meta_cols = [c for c in ("_dataset", "_ruleName", "_runId", "_emittedAt") if c not in seen_cols]
    return payload_cols, meta_cols


def _make_emit_context(
    store: DesktopStore,
    *,
    run_id: str | None,
    rule_id: str,
    rule_name: str,
    schedule_id: str | None = None,
    trigger_source: str = "manual",
    pi_service: ProductIntelService | None = None,
) -> OutputEmitContext:
    def _persist_records_with_hook(**kwargs: Any) -> dict[str, Any]:
        res = store.record_emitted_items(**kwargs)
        persisted_pairs = list(res.get("persistedPairs") or [])
        if persisted_pairs:
            aligned_ids = [str(rid) for rid, _ in persisted_pairs]
            aligned_items = [it for _, it in persisted_pairs]
        else:
            aligned_ids = list(res.get("recordIds") or [])
            aligned_items = list(res.get("persistedItems") or list(kwargs.get("items") or [])[: len(aligned_ids)])
        if pi_service is not None and aligned_ids:
            try:
                pi_service.on_records_persisted(
                    dataset_name=str(kwargs.get("dataset_name") or ""),
                    rule_id=str(kwargs.get("rule_id") or "") or None,
                    record_ids=aligned_ids,
                    items=aligned_items,
                )
            except Exception:
                log.exception(
                    "Product Intel on_records_persisted callback failed (dataset=%s, rule_id=%s, count=%d)",
                    kwargs.get("dataset_name"),
                    kwargs.get("rule_id"),
                    len(aligned_ids),
                )
        return res

    return OutputEmitContext(
        run_id=run_id,
        rule_id=rule_id,
        rule_name=rule_name,
        schedule_id=schedule_id,
        trigger_source=trigger_source,
        persist_records=_persist_records_with_hook,
        attach_cache_refs=store.attach_emitted_record_cache_refs,
        resolve_target=store.resolve_output_target,
        storage_summary=store.active_storage_summary,
    )


def _resolve_dispatch_proxy(
    store: DesktopStore,
    proxy_mode: str | None,
    proxy_id: str | None,
) -> tuple[str, str | None, str | None]:
    pm = str(proxy_mode or "inherit").strip().lower()
    if pm not in ("inherit", "default", "profile", "direct"):
        raise ValueError("代理策略无效。")
    if pm == "direct":
        return "direct", None, "强制直连"
    if pm == "default":
        prof = store.resolve_proxy("__default__")
        if not prof:
            raise ValueError("当前未设置默认代理，或默认代理已被停用。")
        return "default", None, f"默认 · {prof['name']}"
    if pm == "profile":
        pid = str(proxy_id or "").strip()
        if not pid:
            raise ValueError("请选择具体代理网络配置。")
        prof = store.resolve_proxy(pid)
        if not prof:
            raise ValueError("所选代理网络不存在或已被停用。")
        return "profile", prof["id"], prof["name"]
    return "inherit", None, None


def _make_proxy_context(
    store: DesktopStore,
    request_override: dict[str, Any] | None = None,
    *,
    dynamic_proxy_pool: DynamicProxyPoolManager | None = None,
) -> ProxyResolverContext:
    default_override: dict[str, Any] | None = None
    if isinstance(request_override, dict) and request_override:
        if request_override.get("direct") is True:
            default_override = {"direct": True}
        elif request_override.get("server") or request_override.get("host"):
            default_override = dict(request_override)
        else:
            pm = str(request_override.get("proxyMode") or "inherit").strip().lower()
            if pm == "direct":
                default_override = {"direct": True}
            elif pm == "default":
                prof = store.resolve_proxy("__default__")
                if not prof:
                    raise RuntimeError("任务指定的默认代理不存在或已被停用。")
                default_override = prof
            elif pm == "profile":
                prof = store.resolve_proxy(request_override.get("proxyId"))
                if not prof:
                    raise RuntimeError("任务指定的代理网络不存在或已被停用。")
                default_override = prof
    return ProxyResolverContext(
        resolve_profile=store.resolve_proxy,
        list_enabled_profiles=store.list_enabled_proxies_internal,
        default_override=default_override,
        acquire_dynamic=dynamic_proxy_pool.acquire if dynamic_proxy_pool is not None else None,
        report_failure=dynamic_proxy_pool.report_failure if dynamic_proxy_pool is not None else None,
    )


_editor_run = ContextVar("desktop_editor_run", default=False)


def bind_editor_runtime(
    hub: SessionHub,
    store: DesktopStore,
    browsers: DesktopBrowserPool,
    extension_hub: ExtensionBridgeHub | None = None,
) -> None:
    use_session = hub.use

    @asynccontextmanager
    async def use(
        session_id: str | None,
        *,
        headless: bool = True,
        create: bool = True,
        require_browser: bool = True,
    ):
        async with use_session(
            session_id,
            headless=headless,
            create=create,
            require_browser=require_browser,
        ) as captured:
            if captured is None:
                yield None
                return
            sid = captured.session_id
            session = hub.sessions[sid]
            if _editor_run.get() and require_browser:
                selected = create_provider_from_profile(
                    store.get_runtime(),
                    pool=browsers,
                    data_dir=store.data_dir,
                    extension_hub=extension_hub,
                )
                selected.validate()
                selected_headless = bool(getattr(selected, "headless", False))
                if type(session.provider) is not type(selected) or not session.provider.can_reuse_for(selected):
                    old_generation = session.generation
                    await session.close()
                    renewed = BrowserSession(session_id=sid, provider=selected, headless=selected_headless, artifact_dir=hub.artifact_dir)
                    # Queued HTTP operations still hold the old object, but must serialize with this new session.
                    renewed.execution_lock = session.execution_lock
                    hub.sessions[sid] = session = renewed
                    hub.checkpoints.pop(sid, None)
                    hub.step_histories.pop(sid, None)
                    hub.activity[sid].debug_until = 0
                    await hub.broadcast(sid, {"event": "browser.reclaimed", "sessionId": sid, "generation": old_generation})
                session.headless = selected_headless
            yield session

    hub.use = use


class DesktopTaskRunner(ActuatorRunner):
    live_traces: list[StepTrace] | None = None
    live_datasets: dict[str, list[Any]] | None = None

    def __init__(self, execution: TaskExecution, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.execution = execution

    async def _wait_if_paused(self) -> None:
        await self.execution.wait_until_running()

    async def _exec_node_with_policy(self, node, *args, **kwargs):
        await self.execution.wait_until_running()
        # Built-in containers reach the same gate at their child nodes. An installed package runs as one step.
        spec = get_node_spec_map().get(node.type)
        if bool(spec and spec.get("isContainer")) and node.type not in self.node_packages:
            return await super()._exec_node_with_policy(node, *args, **kwargs)
        self.execution.active_steps += 1
        try:
            return await super()._exec_node_with_policy(node, *args, **kwargs)
        finally:
            self.execution.active_steps -= 1
            self.execution.acknowledge_pause()

    async def _exec_chain(self, entry_ids, compiled, session, scope, run_id, traces, datasets, node_outputs):
        if self.live_traces is None:
            self.live_traces = traces
            self.live_datasets = datasets
        await super()._exec_chain(entry_ids, compiled, session, scope, run_id, traces, datasets, node_outputs)


def _enqueue_downstream_code_flows(
    *,
    store: DesktopStore,
    queue: DesktopTaskQueue | None,
    upstream_rule_id: str,
    upstream_run_id: str,
    upstream_chain: list[str],
    kick_queue: bool = True,
) -> list[str]:
    if queue is None or not queue.accepting:
        return []
    chain_set = set(upstream_chain)
    enqueued_run_ids: list[str] = []
    for candidate in store.list_rules():
        if candidate.get("flowKind") != "code":
            continue
        down_id = str(candidate.get("id") or "")
        if not down_id or down_id in chain_set:
            continue
        wf = candidate.get("workflow") if isinstance(candidate.get("workflow"), dict) else {}
        if not bool(wf.get("autoTriggerOnUpstream")):
            continue
        deps = [str(d).strip() for d in (wf.get("dependsOn") or []) if str(d).strip()]
        if upstream_rule_id not in deps:
            continue
        down_run_id = f"run_{uuid.uuid4().hex[:16]}"
        down_req = {
            "inputs": {},
            "proxyMode": "inherit",
            "proxyId": None,
            "dryRun": False,
            "upstreamChain": [*upstream_chain, down_id],
            "triggeredByRuleId": upstream_rule_id,
            "triggeredByRunId": upstream_run_id,
        }
        queue.register_runtime_request(down_run_id, down_req)
        try:
            rt = resolve_code_flow_runtime(store, wf, rule_runtime_id=candidate.get("runtimeId"))
        except Exception:
            rt = store.get_runtime("rt_none")
        store.create_task_run(
            run_id=down_run_id,
            rule_id=down_id,
            rule_name=str(candidate.get("name") or down_id),
            runtime_id=rt["id"],
            runtime_name=rt["name"],
            workflow_snapshot=wf,
            queued_request=down_req,
            trigger_source="upstream",
        )
        enqueued_run_ids.append(down_run_id)
    if enqueued_run_ids and kick_queue:
        queue.kick()
    return enqueued_run_ids


async def execute_desktop_task(
    execution: TaskExecution, store: DesktopStore, hub: SessionHub,
    registry: NodeRegistry, browsers: DesktopBrowserPool,
    node_manager: Any = None,
    extension_hub: ExtensionBridgeHub | None = None,
    pi_service: ProductIntelService | None = None,
    broadcaster: ChangeBroadcaster | None = None,
    queue: DesktopTaskQueue | None = None,
    emit_hook_getter: Callable[[], Any] | None = None,
    dynamic_proxy_pool: DynamicProxyPoolManager | None = None,
) -> None:
    record = execution.record
    run_id = record["runId"]
    started = time.perf_counter()
    await execution.wait_until_running()
    workflow_snapshot = record["workflowSnapshot"]
    shutdown_reason = "服务关闭，任务已中断。"

    # Fail fast if a queued task survived a backend restart with redacted '***' secret inputs
    # and no live in-memory request override.
    if not execution.has_live_request:
        redacted_secret_keys = find_redacted_secret_inputs(
            execution.request.get("inputs"),
            workflow_snapshot.get("inputs") if isinstance(workflow_snapshot, dict) else None,
        )
        if redacted_secret_keys:
            await asyncio.to_thread(
                store.finalize_task_run,
                run_id,
                rule_id=record["ruleId"],
                status="failed",
                duration_ms=(time.perf_counter() - started) * 1000,
                traces=[],
                datasets={},
                total_rows=0,
                error_message=(
                    f"排队任务在服务重启后丢失了内存中的敏感输入参数（{', '.join(redacted_secret_keys)} 已脱敏为 '***'），"
                    "已拒绝以占位符继续执行，请重新触发任务或将凭据保存至加密凭据库。"
                ),
            )
            return

    if is_code_flow_workflow(workflow_snapshot):
        is_dry_run = bool(execution.request.get("dryRun", False))
        is_managed_browser = is_managed_browser_code_flow(workflow_snapshot)
        code_runner: CodeFlowRunner | None = None
        fallback_redactor = SecretRedactor(
            collect_secret_values_from_inputs(
                execution.request.get("inputs"),
                workflow_snapshot.get("inputs") if isinstance(workflow_snapshot, dict) else None,
            )
        )

        async def _on_code_progress(stages: list[dict[str, Any]], datasets: dict[str, list[Any]], label: str) -> None:
            done_cnt = sum(1 for s in stages if s.get("status") == "completed")
            row_cnt = (
                code_runner.live_total_rows
                if code_runner is not None
                else sum(len(v) for v in datasets.values() if isinstance(v, list))
            )
            await asyncio.to_thread(
                store.update_task_progress,
                run_id,
                completed_steps=done_cnt,
                total_steps=max(len(stages), done_cnt),
                current_label=label,
                total_rows=row_cnt,
                traces=stages,
                datasets=datasets,
            )

        async def _on_human_checkpoint(cp: dict[str, Any] | None) -> None:
            execution.active_checkpoint = dict(cp) if cp else None

        managed_runtime: dict[str, Any] | None = None
        if is_managed_browser:
            execution.session_id = f"task_{run_id}"
        else:
            execution.session_id = f"code_{run_id}"
        try:
            if is_managed_browser:
                managed_runtime = resolve_code_flow_runtime(
                    store,
                    workflow_snapshot,
                    explicit_runtime_id=record.get("runtimeId"),
                )
            proxy_ctx = await asyncio.to_thread(
                _make_proxy_context,
                store,
                execution.request,
                dynamic_proxy_pool=dynamic_proxy_pool,
            )
            code_runner = CodeFlowRunner(
                store=store,
                node_manager=node_manager,
                pi_service=pi_service,
                broadcaster=broadcaster,
                proxy_context=proxy_ctx,
                dynamic_proxy_pool=dynamic_proxy_pool,
                hub=hub,
                browsers=browsers,
                extension_hub=extension_hub,
                on_progress=_on_code_progress,
                on_human_checkpoint=_on_human_checkpoint,
                emit_hook_after_persist=emit_hook_getter() if callable(emit_hook_getter) else None,
            )
            execution.runner = code_runner
            execution.stop_browser_run = code_runner.request_stop

            res = await code_runner.run(
                workflow_snapshot,
                inputs=execution.request.get("inputs", {}),
                run_id=run_id,
                rule_id=record["ruleId"],
                rule_name=record["ruleName"],
                dry_run=is_dry_run,
                trigger_source=record.get("triggerSource") or "manual",
                schedule_id=record.get("scheduleId"),
                allow_secrets=True,
                runtime=managed_runtime,
                headless=execution.request.get("headless"),
                browser_session_id=execution.session_id if is_managed_browser else None,
                auto_skip_human=False,
            )
            interrupted = execution.interrupted and res.status == "stopped"
            final_status = "failed" if interrupted else res.status
            diag_payload = {
                "logs": res.logs,
                "traceback": res.traceback,
                "httpStats": res.httpStats,
                "datasetCounts": res.datasetCounts,
            }
            await asyncio.to_thread(
                store.finalize_task_run,
                run_id,
                rule_id=record["ruleId"],
                status=final_status,
                duration_ms=res.durationMs,
                traces=res.stages,
                datasets=res.datasets,
                total_rows=res.totalRows,
                diagnostics=diag_payload,
                error_message=shutdown_reason if interrupted else res.error,
            )
            if not is_dry_run and final_status == "completed":
                chain = list(execution.request.get("upstreamChain") or [record["ruleId"]])
                enqueued_downstream = await asyncio.to_thread(
                    _enqueue_downstream_code_flows,
                    store=store,
                    queue=queue,
                    upstream_rule_id=record["ruleId"],
                    upstream_run_id=run_id,
                    upstream_chain=chain,
                    kick_queue=False,
                )
                if enqueued_downstream and queue is not None:
                    queue.kick()
        except asyncio.CancelledError:
            active_redactor = code_runner.redactor if code_runner is not None else fallback_redactor
            safe_stages = active_redactor.redact_obj(list(code_runner.live_stages or [])) if code_runner is not None else []
            safe_datasets = active_redactor.redact_obj(dict(code_runner.live_datasets or {})) if code_runner is not None else {}
            safe_logs = active_redactor.redact_obj(list(code_runner.live_logs or [])) if code_runner is not None else []
            live_counts = dict(code_runner.live_dataset_counts or {}) if code_runner is not None else {}
            live_total = code_runner.live_total_rows if code_runner is not None else 0
            await asyncio.to_thread(
                store.finalize_task_run,
                run_id,
                rule_id=record["ruleId"],
                status="failed" if execution.interrupted else "stopped",
                duration_ms=(time.perf_counter() - started) * 1000,
                traces=safe_stages,
                datasets=safe_datasets,
                total_rows=live_total,
                diagnostics={"logs": safe_logs, "datasetCounts": live_counts},
                error_message=shutdown_reason if execution.interrupted else None,
            )
            raise
        except Exception as exc:
            active_redactor = code_runner.redactor if code_runner is not None else fallback_redactor
            safe_stages = active_redactor.redact_obj(list(code_runner.live_stages or [])) if code_runner is not None else []
            safe_datasets = active_redactor.redact_obj(dict(code_runner.live_datasets or {})) if code_runner is not None else {}
            safe_logs = active_redactor.redact_obj(list(code_runner.live_logs or [])) if code_runner is not None else []
            live_counts = dict(code_runner.live_dataset_counts or {}) if code_runner is not None else {}
            live_total = code_runner.live_total_rows if code_runner is not None else 0
            await asyncio.to_thread(
                store.finalize_task_run,
                run_id,
                rule_id=record["ruleId"],
                status="failed",
                duration_ms=(time.perf_counter() - started) * 1000,
                traces=safe_stages,
                datasets=safe_datasets,
                total_rows=live_total,
                diagnostics={"logs": safe_logs, "datasetCounts": live_counts},
                error_message=active_redactor.redact_text(str(exc)),
            )
        finally:
            execution.active_checkpoint = None
            execution.runner = None
        return

    workflow = GFlowWorkflow.model_validate(workflow_snapshot)
    graph_redactor = SecretRedactor(
        collect_secret_values_from_inputs(
            execution.request.get("inputs"),
            workflow_snapshot.get("inputs") if isinstance(workflow_snapshot, dict) else None,
        )
    )
    needs_browser = workflow_requires_browser(workflow)
    if needs_browser:
        runtime = store.get_runtime(record["runtimeId"])
        if execution.request.get("headless") is not None:
            runtime = {**runtime, "headless": execution.request["headless"]}
        provider = create_provider_from_profile(
            runtime,
            pool=browsers,
            data_dir=store.data_dir,
            extension_hub=extension_hub,
        )
        provider.validate()
        headless_flag = bool(runtime.get("headless", True))
        current_label = "正在启动浏览器"
    else:
        runtime = store.get_runtime("rt_none")
        provider = NoBrowserProvider()
        headless_flag = True
        current_label = "正在初始化数据流程"
    enabled_nodes = {node.id for node in workflow.nodes if not node.disabled}
    total_steps = len(enabled_nodes)

    completed_nodes: set[str] = set()
    emitted_rows = 0
    last_checkpoint = 0.0
    checkpoint_timer: asyncio.TimerHandle | None = None

    def write_progress(*, checkpoint: bool = False) -> None:
        nonlocal checkpoint_timer, last_checkpoint
        traces = datasets = None
        if checkpoint:
            checkpoint_timer = None
            last_checkpoint = time.monotonic()
            traces = [trace.model_dump() for trace in runner.live_traces or []]
            datasets = runner.live_datasets
        store.update_task_progress(
            run_id, completed_steps=len(completed_nodes), total_steps=total_steps,
            current_label=current_label, total_rows=emitted_rows, traces=traces, datasets=datasets,
        )

    async def _on_event(evt: ActuatorEvent) -> None:
        nonlocal emitted_rows, current_label, checkpoint_timer
        nid = evt.nodeId
        if evt.event == "item.emitted" and isinstance(evt.output, dict):
            emitted_rows += int(evt.output.get("emittedCount") or 0)
        elif evt.event == "loop.iteration" and nid and isinstance(evt.output, dict):
            idx = evt.output.get("index")
            if isinstance(idx, int):
                execution.loop_iterations[nid] = max(execution.loop_iterations.get(nid, 0), idx + 1)
        elif evt.event in ("node.started", "node.completed", "node.failed", "node.skipped", "node.paused", "node.waiting_human", "node.resumed"):
            if evt.event == "node.started" and nid:
                execution.node_statuses[nid] = "running"
                execution.node_errors.pop(nid, None)
                if nid in execution.loop_iterations:
                    execution.loop_iterations[nid] = 0
                execution.active_nodes[nid] = {
                    "nodeId": nid,
                    "slug": evt.slug or nid,
                    "nodeType": evt.nodeType or "",
                    "label": evt.label or evt.slug or nid,
                    "status": "running",
                    "durationMs": 0.0,
                    "startedAt": evt.timestamp,
                    "pageUrl": evt.pageUrl,
                }
            elif evt.event == "node.waiting_human":
                if nid:
                    execution.node_statuses[nid] = "running"
                    if nid in execution.active_nodes and evt.pageUrl:
                        execution.active_nodes[nid]["pageUrl"] = evt.pageUrl
                execution.active_checkpoint = dict(evt.checkpointPrompt) if evt.checkpointPrompt else None
            elif evt.event == "node.resumed":
                execution.active_checkpoint = None
                if nid:
                    execution.node_statuses[nid] = "running"
            elif evt.event == "node.completed" and nid:
                execution.node_statuses[nid] = "success"
                if isinstance(evt.durationMs, (int, float)):
                    execution.node_durations[nid] = float(evt.durationMs)
                execution.active_nodes.pop(nid, None)
                if nid in enabled_nodes:
                    completed_nodes.add(nid)
            elif evt.event == "node.failed" and nid:
                execution.node_statuses[nid] = "error"
                execution.node_errors[nid] = evt.error or "Execution failed"
                execution.active_nodes.pop(nid, None)
            elif evt.event == "node.skipped" and nid:
                execution.node_statuses[nid] = "skipped"
                if evt.error:
                    execution.node_errors[nid] = evt.error
                execution.active_nodes.pop(nid, None)
            elif evt.event == "node.paused" and nid:
                execution.node_statuses[nid] = "idle"
                execution.active_nodes.pop(nid, None)

            status = {
                "node.started": "正在执行",
                "node.completed": "已完成",
                "node.failed": "执行失败",
                "node.skipped": "已跳过",
                "node.paused": "已暂停",
                "node.waiting_human": "等待人工介入",
                "node.resumed": "继续执行",
            }[evt.event]
            current_label = f"{status} {evt.label or evt.slug or ''}".strip()
        elif evt.event in ("run.completed", "run.failed", "run.stopped"):
            execution.active_checkpoint = None
            execution.active_nodes.clear()

        await hub.broadcast(session.session_id, evt.model_dump())

        if evt.event not in ("item.emitted", "node.started", "node.completed", "node.failed", "node.waiting_human", "node.resumed"):
            return
        if evt.event in ("node.failed", "node.waiting_human", "node.resumed") or time.monotonic() - last_checkpoint >= 1:
            if checkpoint_timer is not None:
                checkpoint_timer.cancel()
            write_progress(checkpoint=True)
        else:
            write_progress()
            if checkpoint_timer is None:
                checkpoint_timer = asyncio.get_running_loop().call_later(
                    max(0, 1 - (time.monotonic() - last_checkpoint)), lambda: write_progress(checkpoint=True),
                )

    session_id = f"task_{run_id}"
    session = BrowserSession(session_id=session_id, provider=provider, headless=headless_flag, artifact_dir=hub.artifact_dir)

    graph_proxy_ctx = _make_proxy_context(store, execution.request, dynamic_proxy_pool=dynamic_proxy_pool)
    if (
        isinstance(graph_proxy_ctx.default_override, dict)
        and str(graph_proxy_ctx.default_override.get("sourceType") or "static") == "dynamic_pool"
    ):
        ov_prof = graph_proxy_ctx.default_override
        register_proxy_secrets(graph_redactor, profile=ov_prof)
        if dynamic_proxy_pool is None:
            raise RuntimeError("动态代理池服务未初始化。")
        leased = await dynamic_proxy_pool.acquire(ov_prof, session_key=f"task:{run_id}")
        register_proxy_secrets(graph_redactor, spec=leased)
        graph_proxy_ctx.default_override = {
            "id": leased.id,
            "name": leased.name,
            "protocol": leased.protocol,
            "host": leased.host,
            "port": leased.port,
            "username": leased.username,
            "password": leased.password,
            "bypass": leased.bypass,
        }

    runner = DesktopTaskRunner(
        execution,
        headless=headless_flag,
        artifact_dir=str(hub.artifact_dir),
        on_event=_on_event,
        capture_step_frames=True,
        capture_step_screenshots=store.capture_step_screenshots(),
        capture_step_inputs=True,
        node_packages=registry.packages,
        node_manager=node_manager,
        human_checkpoints=hub.human_checkpoints,
        allow_output_delivery=not bool(execution.request.get("dryRun", False)),
        dry_run=bool(execution.request.get("dryRun", False)),
        emit_context=_make_emit_context(
            store,
            run_id=run_id,
            rule_id=record["ruleId"],
            rule_name=record["ruleName"],
            schedule_id=record.get("scheduleId"),
            trigger_source=record.get("triggerSource") or "manual",
            pi_service=pi_service,
        ),
        proxy_context=graph_proxy_ctx,
    )

    execution.session_id = session_id
    execution.runner = runner
    execution.stop_browser_run = runner.request_stop
    async with hub.lock:
        hub.sessions[session_id] = session
        activity = hub.activity.setdefault(session_id, SessionActivity())
        activity.pending += 1
    try:
        async with session.execution_lock:
            res = await runner.run(workflow_snapshot, inputs=execution.request.get("inputs", {}), session=session)
        interrupted = execution.interrupted and res.status == "stopped"
        final_status = "failed" if interrupted else res.status
        redacted_traces = graph_redactor.redact_obj([t.model_dump() for t in res.traces])
        redacted_err = (
            shutdown_reason
            if interrupted
            else (graph_redactor.redact_text(str(res.error)) if res.error else None)
        )
        store.finalize_task_run(
            run_id, rule_id=record["ruleId"], status=final_status,
            duration_ms=res.durationMs, traces=redacted_traces, datasets=res.datasets,
            error_message=redacted_err,
        )
        if not bool(execution.request.get("dryRun", False)) and final_status == "completed":
            chain = list(execution.request.get("upstreamChain") or [record["ruleId"]])
            _enqueue_downstream_code_flows(
                store=store,
                queue=queue,
                upstream_rule_id=record["ruleId"],
                upstream_run_id=run_id,
                upstream_chain=chain,
            )
    except asyncio.CancelledError:
        store.finalize_task_run(
            run_id, rule_id=record["ruleId"], status="failed" if execution.interrupted else "stopped",
            duration_ms=(time.perf_counter() - started) * 1000,
            traces=graph_redactor.redact_obj([trace.model_dump() for trace in runner.live_traces or []]),
            datasets=runner.live_datasets or {}, error_message=shutdown_reason if execution.interrupted else None,
        )
        raise
    except Exception as exc:
        store.finalize_task_run(
            run_id, rule_id=record["ruleId"], status="failed", duration_ms=0.0,
            traces=graph_redactor.redact_obj([trace.model_dump() for trace in runner.live_traces or []]),
            datasets=runner.live_datasets or {},
            error_message=graph_redactor.redact_text(str(exc)),
        )
    finally:
        if checkpoint_timer is not None:
            checkpoint_timer.cancel()
        execution.active_checkpoint = None
        execution.active_nodes.clear()
        execution.runner = None
        async with hub.lock:
            if hub.sessions.get(session_id) is session:
                hub.sessions.pop(session_id, None)
            hub.activity.pop(session_id, None)
        await session.close()
        await hub.broadcast(
            session_id,
            {"event": "browser.reclaimed", "sessionId": session_id, "generation": session.generation},
        )



def create_desktop_router(
    store: DesktopStore,
    queue: DesktopTaskQueue,
    browsers: DesktopBrowserPool,
    cloak_installer: CloakBrowserInstaller | None = None,
    scheduler: DesktopScheduler | None = None,
    node_manager: Any = None,
    geoip_manager: GeoIpDbManager | None = None,
    extension_hub: ExtensionBridgeHub | None = None,
    broadcaster: ChangeBroadcaster | None = None,
    hub: SessionHub | None = None,
    dynamic_proxy_pool: DynamicProxyPoolManager | None = None,
    auth: ReviewAuth | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/desktop", tags=["desktop"])
    installer = cloak_installer if cloak_installer is not None else CloakBrowserInstaller()
    geoip_mgr = geoip_manager if geoip_manager is not None else GeoIpDbManager(store.data_dir)
    ext_hub = extension_hub if extension_hub is not None else ExtensionBridgeHub(store=store)
    events = broadcaster if broadcaster is not None else ChangeBroadcaster()
    proxy_pool = dynamic_proxy_pool if dynamic_proxy_pool is not None else DynamicProxyPoolManager(store=store)
    dry_run_semaphore = asyncio.Semaphore(2)

    def _attach_pool_status(proxy_item: dict[str, Any]) -> dict[str, Any]:
        if str(proxy_item.get("sourceType") or "static") == "dynamic_pool":
            pid = str(proxy_item.get("id") or "")
            return {
                **proxy_item,
                "poolStatus": proxy_pool.get_pool_status(
                    pid,
                    pool_config=proxy_item.get("poolConfig"),
                ),
            }
        return proxy_item

    def _list_proxies_with_status(
        *,
        enabled_only: bool = False,
        group_name: str | None = None,
        query: str = "",
    ) -> list[dict[str, Any]]:
        items = store.list_proxies(
            enabled_only=enabled_only,
            group_name=group_name,
            query=query,
        )
        return [_attach_pool_status(item) for item in items]

    async def _probe_proxy_profile(
        saved: dict[str, Any],
        *,
        ephemeral: bool = False,
    ) -> dict[str, Any]:
        if str(saved.get("sourceType") or "static") == "dynamic_pool":
            try:
                spec, order_left = await proxy_pool.acquire_for_test(saved, ephemeral=ephemeral)
            except ValueError:
                raise
            except Exception as exc:
                return {
                    "ok": False,
                    "ipv4": None,
                    "ipv6": None,
                    "ipv4LatencyMs": None,
                    "ipv6LatencyMs": None,
                    "latencyMs": None,
                    "countryCode": None,
                    "region": None,
                    "city": None,
                    "timezone": None,
                    "checkedAt": utc_now_iso(),
                    "error": sanitize_proxy_error(exc, saved),
                    "orderLeftCount": None,
                    "leasedEndpoint": None,
                }
            endpoint = format_endpoint_key(spec.host, spec.port)
            res = await test_proxy_egress(spec)
            if res.get("error"):
                res["error"] = sanitize_proxy_error(res["error"], saved, spec)
            res["orderLeftCount"] = order_left
            res["leasedEndpoint"] = endpoint
            if not res.get("ok") and not ephemeral and saved.get("id"):
                proxy_pool.report_failure(
                    str(saved["id"]),
                    endpoint,
                    reason=str(res.get("error") or "connectivity test failed"),
                )
            return res
        spec = ProxySpec.from_dict(saved)
        res = await test_proxy_egress(spec)
        if res.get("error"):
            res["error"] = sanitize_proxy_error(res["error"], saved, spec)
        return res

    @router.get("/health")
    async def desktop_health() -> dict[str, Any]:
        health: dict[str, Any] = {
            "status": "ok",
            "service": "product-hub",
            "revision": events.revision,
        }
        try:
            active_rt = store.get_runtime()
            ext_cfg = active_rt.get("extensionConfig") if isinstance(active_rt.get("extensionConfig"), dict) else {}
            target_browser = str(ext_cfg.get("targetBrowser") or "auto")
            is_ext = active_rt.get("kind") == "extension-bridge"
            health["activeRuntime"] = {
                "id": active_rt.get("id"),
                "name": active_rt.get("name"),
                "kind": active_rt.get("kind"),
                "extensionConnected": bool(ext_hub.pick_client(target_browser) is not None) if is_ext else False,
                "targetBrowser": target_browser if is_ext else None,
            }
        except Exception:
            pass
        return health

    @router.get("/revision")
    async def get_revision() -> dict[str, Any]:
        return events.snapshot()

    @router.get("/events")
    async def stream_desktop_events() -> EventSourceResponse:
        return EventSourceResponse(events.subscribe(), ping=15)

    @router.post("/probe/http")
    async def probe_http_api(req: HttpProbeRequest) -> dict[str, Any]:
        try:
            return await probe_http_endpoint(req)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"HTTP 探测请求失败：{exc}") from exc

    def _resolve_recon_runtime(runtime_id: str | None, *, headless: bool) -> dict[str, Any]:
        try:
            cand = runtime_id if (runtime_id and runtime_id != "rt_none") else None
            rt = store.get_runtime(cand)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc
        if not rt or rt.get("id") == "rt_none":
            raise HTTPException(status_code=422, detail="浏览器侦察需要有效的浏览器运行环境（不能为 rt_none）。")
        return {**rt, "headless": bool(headless)}

    async def _resolve_recon_proxy(proxy_profile: str | None) -> ProxySpec | None:
        raw = str(proxy_profile or "").strip()
        if not raw or raw.lower() == "direct":
            return None
        if "://" in raw:
            try:
                return parse_proxy_url(raw, name="侦察代理")
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        prof = store.resolve_proxy(raw)
        if not prof:
            raise HTTPException(status_code=404, detail=f"找不到或已停用指定的代理配置：{raw}")
        if str(prof.get("sourceType") or "static") == "dynamic_pool":
            try:
                return await proxy_pool.acquire(prof, session_key=f"recon:{uuid.uuid4().hex[:8]}")
            except Exception as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"动态代理池获取节点失败：{sanitize_proxy_error(exc, prof)}",
                ) from exc
        return ProxySpec.from_dict(prof)

    @router.post("/browser/recon")
    async def browser_recon_page(req: BrowserReconRequest) -> dict[str, Any]:
        rt = _resolve_recon_runtime(req.runtimeId, headless=req.headless)
        proxy_spec = await _resolve_recon_proxy(req.proxyProfile)
        try:
            provider = create_provider_from_profile(
                rt,
                pool=browsers,
                data_dir=store.data_dir,
                extension_hub=ext_hub,
                force_ephemeral=True,
                load_storage_snapshot=True,
                expose_cdp=False,
            )
            provider.validate()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        eph_art_dir = store.data_dir / "ephemeral-artifacts" / f"recon_{uuid.uuid4().hex[:10]}"
        eph_art_dir.mkdir(parents=True, exist_ok=True)
        session = BrowserSession(
            session_id=f"recon_{uuid.uuid4().hex[:10]}",
            provider=provider,
            headless=bool(req.headless),
            artifact_dir=eph_art_dir,
        )
        try:
            async with asyncio.timeout(_BROWSER_RECON_TIMEOUT_SEC):
                if proxy_spec is not None:
                    await session.switch_proxy(proxy_spec, apply_scope="all", preserve_state=False, reopen_url=False)
                report = await session.recon_page(
                    url=req.url,
                    wait_until=req.waitUntil,
                    settle_ms=req.settleMs,
                )
                cookies_count = 0
                if session.context is not None:
                    try:
                        cookies_count = len(await session.context.cookies())
                    except Exception:
                        cookies_count = 0
                raw_apis = session.inspect_captured_apis(include_sample=True, limit=10).get("apis") or []
                dom = report.get("dom") if isinstance(report.get("dom"), dict) else {}
                diagnostics = report.get("diagnostics") if isinstance(report.get("diagnostics"), dict) else {}

                api_candidates: list[dict[str, Any]] = []
                for api in raw_apis:
                    if not isinstance(api, dict):
                        continue
                    schema = api.get("schema")
                    top_keys = list(schema.keys())[:20] if isinstance(schema, dict) else []
                    api_candidates.append({
                        "url": _sanitize_recon_url(api.get("url")),
                        "method": api.get("method"),
                        "status": api.get("status"),
                        "contentType": api.get("contentType"),
                        "topKeys": top_keys,
                        "schema": _redact_recon_obj(schema, depth=3),
                        "detectedListPaths": api.get("detectedListPaths") or [],
                        "sample": _redact_recon_obj(sample_value(api.get("sampleBody"), depth=3), depth=3),
                    })

                final_url = _sanitize_recon_url(dom.get("url") or req.url)
                anti_bot = _redact_recon_obj(diagnostics, depth=3)
                if isinstance(anti_bot, dict) and anti_bot.get("finalUrl"):
                    anti_bot["finalUrl"] = _sanitize_recon_url(anti_bot["finalUrl"])
                if isinstance(anti_bot, dict) and anti_bot.get("redirectedFrom"):
                    anti_bot["redirectedFrom"] = _sanitize_recon_url(anti_bot["redirectedFrom"])

                return {
                    "ok": True,
                    "runtimeId": rt["id"],
                    "finalUrl": final_url,
                    "title": str(dom.get("title") or "")[:300],
                    "antiBotHints": anti_bot,
                    "listCandidates": _redact_recon_obj(dom.get("repeatingCollections") or [], depth=4),
                    "paginationControls": _redact_recon_obj(dom.get("paginationControls") or [], depth=3),
                    "detailLandmarks": _redact_recon_obj(dom.get("detailLandmarks") or {}, depth=3),
                    "apiCandidates": api_candidates,
                    "cookiesCount": cookies_count,
                }
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=f"浏览器页面侦察超时（超过 {int(_BROWSER_RECON_TIMEOUT_SEC)} 秒）。",
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"浏览器页面侦察失败：{exc}") from exc
        finally:
            try:
                await asyncio.wait_for(session.close(), timeout=10.0)
            except Exception:
                pass
            import shutil
            shutil.rmtree(eph_art_dir, ignore_errors=True)

    @router.post("/browser/inspect")
    async def browser_inspect_dom(req: BrowserInspectRequest) -> dict[str, Any]:
        rt = _resolve_recon_runtime(req.runtimeId, headless=req.headless)
        proxy_spec = await _resolve_recon_proxy(req.proxyProfile)
        try:
            provider = create_provider_from_profile(
                rt,
                pool=browsers,
                data_dir=store.data_dir,
                extension_hub=ext_hub,
                force_ephemeral=True,
                load_storage_snapshot=True,
                expose_cdp=False,
            )
            provider.validate()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        eph_art_dir = store.data_dir / "ephemeral-artifacts" / f"inspect_{uuid.uuid4().hex[:10]}"
        eph_art_dir.mkdir(parents=True, exist_ok=True)
        session = BrowserSession(
            session_id=f"inspect_{uuid.uuid4().hex[:10]}",
            provider=provider,
            headless=bool(req.headless),
            artifact_dir=eph_art_dir,
        )
        try:
            async with asyncio.timeout(_BROWSER_RECON_TIMEOUT_SEC):
                if proxy_spec is not None:
                    await session.switch_proxy(proxy_spec, apply_scope="all", preserve_state=False, reopen_url=False)
                page = await session.ensure_started()
                target_url = (
                    req.url
                    if req.url.startswith(("http://", "https://", "file://", "about:", "data:"))
                    else f"https://{req.url}"
                )
                await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)

                action_results: list[dict[str, Any]] = []
                for act in req.actions:
                    act_res = await session.interact_probe(
                        action_type=act.actionType,
                        strategy=act.strategy,
                        selector=act.selector,
                        role_name=act.roleName,
                        has_text=act.hasText,
                        text=act.text,
                        press_enter=act.pressEnter,
                        url=act.url,
                        wait_ms=act.waitMs,
                        frame_chain=act.frameChain,
                    )
                    if isinstance(act_res, dict):
                        if act_res.get("previousUrl"):
                            act_res["previousUrl"] = _sanitize_recon_url(act_res["previousUrl"])
                        if act_res.get("currentUrl"):
                            act_res["currentUrl"] = _sanitize_recon_url(act_res["currentUrl"])
                    action_results.append(_redact_recon_obj(act_res, depth=3))

                sel = (req.selector or "").strip() or "body"
                dom_tree = await session.inspect_dom(
                    selector=sel,
                    max_depth=4,
                    max_children=12,
                    max_nodes=120,
                    include_attributes=True,
                )

                cur_page = session.current_page
                matched_count = 0
                matched_samples: list[dict[str, Any]] = []
                if req.selector and req.selector.strip():
                    probe_matches = await cur_page.evaluate(
                        """([selector, limit]) => {
                          const els = Array.from(document.querySelectorAll(selector));
                          return {
                            count: els.length,
                            samples: els.slice(0, limit).map((el) => ({
                              tag: el.tagName.toLowerCase(),
                              id: el.id || '',
                              className: typeof el.className === 'string' ? el.className.slice(0, 120) : '',
                              text: (el.innerText || el.textContent || '').trim().slice(0, 200),
                              href: el.getAttribute('href'),
                              src: el.getAttribute('src'),
                            })),
                          };
                        }""",
                        [req.selector.strip(), int(req.limit)],
                    )
                    if isinstance(probe_matches, dict):
                        matched_count = int(probe_matches.get("count") or 0)
                        matched_samples = _redact_recon_obj(probe_matches.get("samples") or [], depth=3)

                return {
                    "ok": True,
                    "runtimeId": rt["id"],
                    "finalUrl": _sanitize_recon_url(cur_page.url),
                    "title": str(await cur_page.title())[:300],
                    "selector": sel,
                    "matchedCount": matched_count,
                    "matchedSamples": matched_samples,
                    "domTree": _redact_recon_obj(dom_tree, depth=6),
                    "actionResults": action_results,
                }
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=f"浏览器 DOM 检查超时（超过 {int(_BROWSER_RECON_TIMEOUT_SEC)} 秒）。",
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"浏览器 DOM 检查失败：{exc}") from exc
        finally:
            try:
                await asyncio.wait_for(session.close(), timeout=10.0)
            except Exception:
                pass
            import shutil
            shutil.rmtree(eph_art_dir, ignore_errors=True)

    def _enrich_task_page(page_data: dict[str, Any]) -> dict[str, Any]:
        pending = queue.pending_checkpoints()
        for item in page_data.get("tasks", ()):
            active = item.get("status") in ("queued", "running", "pausing", "paused")
            live = queue.live_summary(item["runId"]) if active else None
            item["sessionId"] = live["sessionId"] if live else None
            item["activeCheckpoint"] = live["activeCheckpoint"] if live else None
        stats = dict(page_data.get("stats") or {})
        stats["waitingHuman"] = len(pending)
        page_data["stats"] = stats
        page_data["pendingCheckpoints"] = pending
        return page_data

    def _enrich_task_detail(detail: dict[str, Any]) -> dict[str, Any]:
        active = detail.get("status") in ("queued", "running", "pausing", "paused")
        live = queue.live_detail(detail["runId"]) if active else None
        if live is None:
            detail["sessionId"] = None
            detail["activeCheckpoint"] = None
            detail["liveState"] = None
            return detail
        detail["sessionId"] = live["sessionId"]
        detail["activeCheckpoint"] = live["activeCheckpoint"]
        detail["liveState"] = live["liveState"]
        if live["traces"]:
            detail["traces"] = live["traces"]
        if live.get("stages") is not None:
            detail["stages"] = live["stages"]
        if live["datasets"] is not None:
            detail["datasets"] = live["datasets"]
            detail["totalRows"] = (
                int(live["totalRows"])
                if live.get("totalRows") is not None
                else sum(len(rows) for rows in live["datasets"].values() if isinstance(rows, list))
            )
        elif live.get("totalRows") is not None:
            detail["totalRows"] = int(live["totalRows"])
        if live.get("datasetCounts") is not None:
            detail["datasetCounts"] = live["datasetCounts"]
        if live.get("logs") is not None:
            detail["logs"] = live["logs"]
        return detail

    @router.get("/csrf-token")
    async def get_desktop_csrf_token(request: Request, response: Response) -> dict[str, str]:
        review_auth = getattr(request.app.state, "review_auth", None) or auth
        if review_auth is None:
            raise HTTPException(status_code=500, detail="ReviewAuth is not configured.")
        return {"csrfToken": ensure_csrf_token(request, response, review_auth)}

    @router.get("/bootstrap")
    async def desktop_bootstrap() -> dict[str, Any]:
        def _build_bootstrap() -> dict[str, Any]:
            store.refresh_browser_installations()
            runtimes = store.list_runtimes()
            task_page = _enrich_task_page(store.task_page())
            schedule_data = store.list_schedules()
            active_rt = next((r for r in runtimes if r["isDefault"]), runtimes[0] if runtimes else None)
            return {
                "status": "ok",
                "revision": events.revision,
                "dataDir": str(store.data_dir),
                "rules": store.list_rules(),
                "sharedModules": store.list_shared_modules(),
                "secretProfiles": store.list_secret_profiles(),
                "tasks": task_page["tasks"],
                "taskStats": task_page["stats"],
                "taskTotal": task_page["total"],
                "taskMaxParallel": task_page["maxParallel"],
                "taskCaptureStepScreenshots": task_page["captureStepScreenshots"],
                "schedulerSettings": store.scheduler_settings(),
                "missedSchedules": store.list_missed_alerts(),
                "pendingCheckpoints": task_page["pendingCheckpoints"],
                "schedules": schedule_data["schedules"],
                "scheduleStats": schedule_data["stats"],
                "storageStatus": store.storage_status(),
                "outputTargets": store.list_output_targets(),
                "proxies": _list_proxies_with_status(),
                "dataStats": store.emitted_data_summary()["stats"],
                "runtimes": runtimes,
                "activeRuntime": active_rt,
            }

        return await asyncio.to_thread(_build_bootstrap)

    # ── Generic Encrypted Secret Profiles ────────────────────────────────────

    @router.get("/secrets")
    async def list_secret_profiles() -> dict[str, Any]:
        return {"secrets": store.list_secret_profiles()}

    @router.get("/secrets/{name_or_id}")
    async def get_secret_profile(name_or_id: str) -> dict[str, Any]:
        try:
            return store.get_secret_profile(name_or_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的凭据配置。") from exc

    @router.post("/secrets", status_code=201)
    async def create_secret_profile(req: SecretProfileCreateRequest) -> dict[str, Any]:
        try:
            return store.save_secret_profile(
                req.name,
                description=req.description,
                fields=req.fields,
                create_only=req.createOnly,
            )
        except SecretProfileConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.put("/secrets/{name_or_id}")
    async def upsert_secret_profile(name_or_id: str, req: SecretProfileUpdateRequest) -> dict[str, Any]:
        try:
            target_name = req.name if (req.name is not None and req.name.strip()) else name_or_id
            return store.save_secret_profile(
                target_name,
                description=req.description,
                fields=req.fields,
                delete_fields=req.deleteFields,
                lookup_key=name_or_id,
            )
        except SecretProfileConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/secrets/{name_or_id}")
    async def delete_secret_profile(name_or_id: str) -> dict[str, Any]:
        deleted = store.delete_secret_profile(name_or_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="找不到要删除的凭据配置。")
        return {"deleted": True, **deleted}

    # ── Shared Python Modules ────────────────────────────────────────────────

    @router.get("/shared-modules")
    async def list_shared_modules() -> dict[str, Any]:
        return {"modules": store.list_shared_modules()}

    @router.get("/shared-modules/{name}")
    async def get_shared_module(name: str) -> dict[str, Any]:
        try:
            return store.get_shared_module(name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到共享模块 '{name}'。") from exc

    @router.put("/shared-modules/{name}")
    async def save_shared_module(name: str, req: SharedModuleUpsertRequest) -> dict[str, Any]:
        try:
            return store.save_shared_module(
                name,
                code=req.code,
                description=req.description,
                expected_version=req.expectedVersion,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/shared-modules/{name}")
    async def delete_shared_module(name: str, force: bool = Query(default=False)) -> Any:
        try:
            deleted = store.delete_shared_module(name, force=force)
        except SharedModuleInUseError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": str(exc),
                    "name": exc.name,
                    "referencedBy": exc.referenced_by,
                },
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail=f"找不到要删除的共享模块 '{name}'。")
        return {"deleted": True, "name": name}

    @router.get("/rules")
    async def list_rules() -> dict[str, Any]:
        return {"rules": store.list_rules()}

    @router.get("/rules/{rule_id}")
    async def get_rule(rule_id: str) -> dict[str, Any]:
        try:
            return store.get_rule(rule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的流程。") from exc

    @router.post("/rules")
    async def create_or_save_rule(req: RuleSaveRequest) -> dict[str, Any]:
        return save_workflow(req.workflow, req.runtimeId, expected_version=req.expectedVersion)

    @router.put("/rules/{rule_id}")
    async def update_rule(rule_id: str, req: RuleSaveRequest) -> dict[str, Any]:
        wf = {**req.workflow, "id": rule_id}
        return save_workflow(wf, req.runtimeId, expected_version=req.expectedVersion)

    def save_workflow(
        workflow: dict[str, Any],
        runtime_id: str | None,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        try:
            if is_code_flow_workflow(workflow):
                normalized = normalize_code_flow_workflow(workflow, validate_syntax=True)
                if is_managed_browser_code_flow(normalized):
                    existing_rt_id: str | None = None
                    wf_id = str(normalized.get("id") or "").strip()
                    if wf_id:
                        try:
                            existing_rt_id = store.get_rule(wf_id).get("runtimeId")
                        except KeyError:
                            existing_rt_id = None
                    resolved_rt = resolve_code_flow_runtime(
                        store,
                        normalized,
                        explicit_runtime_id=runtime_id,
                        rule_runtime_id=existing_rt_id,
                    )
                    return store.save_rule(normalized, runtime_id=resolved_rt["id"], expected_version=expected_version)
                return store.save_rule(normalized, runtime_id="rt_none", expected_version=expected_version)
            normalized = GFlowWorkflow.model_validate(workflow).model_dump(mode="json")
            if normalized["version"] != "1.0":
                raise HTTPException(status_code=422, detail="流程文件需要使用 GeeFox 1.0 格式。")
            for key in ("id", "name"):
                if key not in workflow:
                    normalized.pop(key)
            return store.save_rule(normalized, runtime_id=runtime_id, expected_version=expected_version)
        except ValidationError as exc:
            first = exc.errors(include_input=False)[0]
            field = ".".join(map(str, first["loc"]))
            raise HTTPException(status_code=422, detail=f"流程文件的数据格式不正确（{field}）。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc

    @router.get("/rules/{rule_id}/snapshots")
    async def list_rule_snapshots(rule_id: str) -> dict[str, Any]:
        try:
            store.get_rule(rule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的流程。") from exc
        return {"ruleId": rule_id, "snapshots": store.list_rule_snapshots(rule_id)}

    @router.post("/rules/{rule_id}/snapshots/{version}/rollback")
    async def rollback_rule_snapshot(rule_id: str, version: int) -> dict[str, Any]:
        try:
            return store.rollback_rule_snapshot(rule_id, version)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到流程 '{rule_id}' 的 v{version} 快照。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/rules/{rule_id}/dry-run")
    async def dry_run_rule(rule_id: str, req: RuleDryRunRequest | None = None) -> dict[str, Any]:
        body = req or RuleDryRunRequest()
        try:
            rule = store.get_rule(rule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的流程。") from exc
        wf = rule["workflow"]
        wf_timeout = float(wf.get("timeoutSeconds") or _DEFAULT_DRY_RUN_TIMEOUT_SEC) if isinstance(wf, dict) else _DEFAULT_DRY_RUN_TIMEOUT_SEC
        effective_timeout = (
            float(body.timeoutSeconds)
            if body.timeoutSeconds is not None
            else min(wf_timeout, _DEFAULT_DRY_RUN_TIMEOUT_SEC)
        )
        if is_code_flow_workflow(wf):
            eff_wf = dict(wf)
            if body.browserMode is not None:
                eff_wf["browserMode"] = body.browserMode
                if body.browserMode == "none" and body.browserCdpEnabled is None:
                    eff_wf["browserCdpEnabled"] = False
            if body.browserCdpEnabled is not None:
                eff_wf["browserCdpEnabled"] = body.browserCdpEnabled
            if body.previewSessionId is not None and not _PREVIEW_SESSION_ID_RE.fullmatch(body.previewSessionId):
                raise HTTPException(
                    status_code=422,
                    detail="previewSessionId 格式无效（须符合 ^dry_[a-zA-Z0-9_-]{8,48}$）。",
                )
            try:
                eff_wf = normalize_code_flow_workflow(eff_wf, validate_syntax=True)
                validate_code_flow_inputs(eff_wf, body.inputs)
                managed_rt: dict[str, Any] | None = None
                if is_managed_browser_code_flow(eff_wf):
                    managed_rt = resolve_code_flow_runtime(
                        store,
                        eff_wf,
                        explicit_runtime_id=body.runtimeId,
                        rule_runtime_id=rule.get("runtimeId"),
                    )
                    check_rt = {**managed_rt, "headless": bool(body.headless)} if body.headless is not None else managed_rt
                    create_provider_from_profile(
                        check_rt,
                        pool=browsers,
                        data_dir=store.data_dir,
                        extension_hub=ext_hub,
                        force_ephemeral=True,
                        load_storage_snapshot=True,
                        expose_cdp=bool(eff_wf.get("browserCdpEnabled")),
                    ).validate()
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc
            except (ValidationError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            eff_auto_skip = (
                bool(body.autoSkipHuman)
                if body.autoSkipHuman is not None
                else (not bool(body.previewSessionId))
            )
            async with dry_run_semaphore:
                code_runner = CodeFlowRunner(
                    store=store,
                    node_manager=node_manager,
                    pi_service=None,
                    broadcaster=events,
                    proxy_context=_make_proxy_context(store, None, dynamic_proxy_pool=proxy_pool),
                    dynamic_proxy_pool=proxy_pool,
                    hub=hub,
                    browsers=browsers,
                    extension_hub=ext_hub,
                )
                res = await code_runner.run(
                    eff_wf,
                    inputs=body.inputs,
                    rule_id=rule["id"],
                    rule_name=rule["name"],
                    dry_run=True,
                    mode="dry_run",
                    timeout_seconds=effective_timeout,
                    allow_secrets=True,
                    runtime=managed_rt,
                    headless=body.headless,
                    browser_session_id=body.previewSessionId,
                    load_storage_snapshot=True,
                    auto_skip_human=eff_auto_skip,
                )
            return res.to_dict()

        # Graph flow dry-run fallback
        try:
            gflow = GFlowWorkflow.model_validate(wf)
            for field in gflow.inputs:
                value = body.inputs.get(field.name, field.default)
                if field.required and isinstance(value, str) and not value.strip():
                    value = None
                validate_output(value, field, field.name)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        async with dry_run_semaphore:
            runner = ActuatorRunner(
                headless=True,
                artifact_dir=str(store.data_dir / "artifacts"),
                node_manager=node_manager,
                auto_skip_human_checkpoint=True,
                allow_output_delivery=False,
                dry_run=True,
                proxy_context=_make_proxy_context(store, None, dynamic_proxy_pool=proxy_pool),
            )
            try:
                async with asyncio.timeout(effective_timeout):
                    run_res = await runner.run(gflow, inputs=body.inputs)
            except TimeoutError:
                runner.request_stop()
                return {
                    "ok": False,
                    "ruleId": rule["id"],
                    "flowKind": "graph",
                    "status": "failed",
                    "error": f"试跑超时（超过 {effective_timeout:g} 秒）。",
                    "dryRun": True,
                }
        dumped = run_res.model_dump()
        dumped["ok"] = run_res.status == "completed"
        dumped["ruleId"] = rule["id"]
        dumped["flowKind"] = "graph"
        dumped["dryRun"] = True
        return dumped

    @router.post("/code-flows/dry-run")
    async def dry_run_inline_code_flow(req: InlineCodeFlowDryRunRequest) -> dict[str, Any]:
        if req.previewSessionId is not None and not _PREVIEW_SESSION_ID_RE.fullmatch(req.previewSessionId):
            raise HTTPException(
                status_code=422,
                detail="previewSessionId 格式无效（须符合 ^dry_[a-zA-Z0-9_-]{8,48}$）。",
            )
        try:
            wf = normalize_code_flow_workflow(req.workflow, validate_syntax=True)
            validate_code_flow_inputs(wf, req.inputs)
            managed_rt: dict[str, Any] | None = None
            if is_managed_browser_code_flow(wf):
                managed_rt = resolve_code_flow_runtime(
                    store,
                    wf,
                    explicit_runtime_id=req.runtimeId,
                )
                if managed_rt.get("kind") == "extension-bridge":
                    raise ValueError(
                        "未保存的内联试跑禁止使用 Product Hub 插件连接，请先保存流程或改用托管 Chromium 运行环境。"
                    )
                check_rt = {**managed_rt, "headless": bool(req.headless)} if req.headless is not None else managed_rt
                create_provider_from_profile(
                    check_rt,
                    pool=browsers,
                    data_dir=store.data_dir,
                    extension_hub=ext_hub,
                    force_ephemeral=True,
                    load_storage_snapshot=False,
                    expose_cdp=bool(wf.get("browserCdpEnabled")),
                ).validate()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        wf_timeout = float(wf.get("timeoutSeconds") or _DEFAULT_DRY_RUN_TIMEOUT_SEC)
        effective_timeout = (
            float(req.timeoutSeconds)
            if req.timeoutSeconds is not None
            else min(wf_timeout, _DEFAULT_DRY_RUN_TIMEOUT_SEC)
        )
        eff_auto_skip = (
            bool(req.autoSkipHuman)
            if req.autoSkipHuman is not None
            else (not bool(req.previewSessionId))
        )
        async with dry_run_semaphore:
            code_runner = CodeFlowRunner(
                store=store,
                node_manager=node_manager,
                pi_service=None,
                broadcaster=events,
                proxy_context=_make_proxy_context(store, None, dynamic_proxy_pool=proxy_pool),
                dynamic_proxy_pool=proxy_pool,
                hub=hub,
                browsers=browsers,
                extension_hub=ext_hub,
            )
            res = await code_runner.run(
                wf,
                inputs=req.inputs,
                rule_id=str(wf.get("id") or "inline_code_flow"),
                rule_name=str(wf.get("name") or "Inline Code Flow"),
                dry_run=True,
                mode="dry_run",
                timeout_seconds=effective_timeout,
                allow_secrets=False,
                runtime=managed_rt,
                headless=req.headless,
                browser_session_id=req.previewSessionId,
                load_storage_snapshot=False,
                auto_skip_human=eff_auto_skip,
            )
        return res.to_dict()

    @router.delete("/rules/{rule_id}")
    async def delete_rule(rule_id: str) -> dict[str, Any]:
        if not store.delete_rule(rule_id):
            raise HTTPException(status_code=404, detail="找不到要删除的流程。")
        return {"deleted": rule_id}

    @router.get("/rules/{rule_id}/agent-threads")
    async def list_agent_threads(rule_id: str) -> dict[str, Any]:
        return {"threads": store.list_agent_threads(rule_id)}

    @router.get("/rules/{rule_id}/agent-threads/{thread_id}")
    async def get_agent_thread(rule_id: str, thread_id: str) -> dict[str, Any]:
        record = store.get_agent_thread(rule_id, thread_id)
        if record is None:
            raise HTTPException(status_code=404, detail="找不到该对话记录。")
        return record

    @router.put("/rules/{rule_id}/agent-threads/{thread_id}")
    async def save_agent_thread(rule_id: str, thread_id: str, req: AgentThreadSaveRequest) -> dict[str, Any]:
        return store.save_agent_thread(
            rule_id,
            thread_id,
            title=req.title,
            messages=req.messages,
            last_status=req.lastStatus,
            preview=req.preview,
        )

    @router.delete("/rules/{rule_id}/agent-threads/{thread_id}")
    async def delete_agent_thread(rule_id: str, thread_id: str) -> dict[str, Any]:
        deleted = store.delete_agent_thread(rule_id, thread_id)
        return {"deleted": thread_id if deleted else None, "ruleId": rule_id}

    @router.get("/tasks")
    async def list_tasks(
        page: int = Query(1, ge=1),
        pageSize: int = Query(30, ge=1, le=100),
        q: str = Query("", max_length=200),
        status: Literal["queued", "running", "pausing", "paused", "completed", "failed", "stopped"] | None = None,
        ruleId: str | None = Query(None, max_length=120),
    ) -> dict[str, Any]:
        return _enrich_task_page(store.task_page(page=page, page_size=pageSize, query=q, status=status, rule_id=ruleId))

    @router.put("/tasks/settings")
    async def update_task_settings(req: TaskSettingsRequest) -> dict[str, Any]:
        scheduler_patch = (
            req.schedulerSettings.model_dump(exclude_none=True)
            if req.schedulerSettings is not None
            else {}
        )
        if req.maxParallel is None and req.captureStepScreenshots is None and not scheduler_patch:
            raise HTTPException(status_code=422, detail="请至少提供一项需要更新的任务设置。")
        if req.maxParallel is not None:
            store.set_max_parallel_tasks(req.maxParallel)
            queue.kick()
        if req.captureStepScreenshots is not None:
            store.set_capture_step_screenshots(req.captureStepScreenshots)
        if scheduler_patch:
            try:
                store.set_scheduler_settings(scheduler_patch)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if scheduler is not None:
                scheduler.notify()
        return {
            "maxParallel": store.max_parallel_tasks(),
            "captureStepScreenshots": store.capture_step_screenshots(),
            "schedulerSettings": store.scheduler_settings(),
        }

    @router.get("/tasks/{run_id}")
    async def get_task(run_id: str) -> dict[str, Any]:
        try:
            return _enrich_task_detail(store.get_task(run_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该任务执行记录。") from exc

    @router.post("/tasks/run", status_code=202)
    async def trigger_task_run(req: TaskTriggerRequest) -> dict[str, Any]:
        if not queue.accepting:
            raise HTTPException(status_code=503, detail="任务队列暂时不可用，请稍后重试。")
        try:
            rule = store.get_rule(req.ruleId)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到要执行的流程。") from exc

        workflow_snapshot = rule["workflow"]
        try:
            if is_code_flow_workflow(workflow_snapshot):
                validate_code_flow_inputs(workflow_snapshot, req.inputs)
                if is_managed_browser_code_flow(workflow_snapshot):
                    try:
                        runtime = resolve_code_flow_runtime(
                            store,
                            workflow_snapshot,
                            explicit_runtime_id=req.runtimeId,
                            rule_runtime_id=rule.get("runtimeId"),
                        )
                    except KeyError as exc:
                        raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc
                    check_rt = {**runtime, "headless": bool(req.headless)} if req.headless is not None else runtime
                    provider = create_provider_from_profile(
                        check_rt,
                        pool=browsers,
                        data_dir=store.data_dir,
                        extension_hub=ext_hub,
                        expose_cdp=bool(workflow_snapshot.get("browserCdpEnabled")),
                    )
                    provider.validate()
                else:
                    runtime = store.get_runtime("rt_none")
            else:
                workflow = GFlowWorkflow.model_validate(workflow_snapshot)
                for field in workflow.inputs:
                    value = req.inputs.get(field.name, field.default)
                    if field.required and isinstance(value, str) and not value.strip():
                        value = None
                    validate_output(value, field, field.name)
                needs_browser = workflow_requires_browser(workflow)
                if needs_browser:
                    try:
                        runtime = store.get_runtime(req.runtimeId)
                    except KeyError as exc:
                        raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc
                    if req.headless is not None:
                        runtime = {**runtime, "headless": req.headless}
                    provider = create_provider_from_profile(runtime, pool=browsers, data_dir=store.data_dir)
                    ensure_cloak_engine(workflow, provider.kind, node_manager=node_manager)
                    provider.validate()
                else:
                    runtime = store.get_runtime("rt_none")
            pm, pid, pname = _resolve_dispatch_proxy(store, req.proxyMode, req.proxyId)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="流程结构无效，请在编排器检查后再运行。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        run_id = f"run_{uuid.uuid4().hex[:16]}"
        live_request = {
            "inputs": req.inputs,
            "headless": req.headless,
            "proxyMode": pm,
            "proxyId": pid,
            "dryRun": bool(req.dryRun),
        }
        queue.register_runtime_request(run_id, live_request)
        task_record = store.create_task_run(
            run_id=run_id, rule_id=rule["id"], rule_name=rule["name"],
            runtime_id=runtime["id"], runtime_name=runtime["name"], workflow_snapshot=workflow_snapshot,
            queued_request=live_request,
            proxy_mode=pm,
            proxy_id=pid,
            proxy_name=pname,
        )
        queue.kick()
        return task_record

    @router.post("/tasks/stop-all")
    async def stop_all_active_tasks() -> dict[str, Any]:
        stopped_ids: set[str] = set()
        # 1. Cancel all queued tasks first so they do not claim freed slots.
        while True:
            queued_batch = store.task_page(page=1, page_size=200, status="queued").get("tasks") or []
            if not queued_batch:
                break
            progressed = False
            for item in queued_batch:
                rid = item.get("runId")
                if rid and store.cancel_queued_task(rid):
                    stopped_ids.add(rid)
                    progressed = True
            if not progressed:
                break

        # 2. Request stop on every active running/paused task and wait briefly for cleanup.
        active_tasks: list[asyncio.Task[Any]] = []
        for rid, (_, task) in list(queue._active.items()):  # noqa: SLF001
            if queue.stop(rid):
                stopped_ids.add(rid)
                active_tasks.append(task)
        if active_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*active_tasks, return_exceptions=True), timeout=3.0)
            except asyncio.TimeoutError:
                pass

        # 3. Clean up any remaining non-queued active rows not tracked by the in-memory pool.
        for status_filter in ("running", "pausing", "paused"):
            remaining = store.task_page(page=1, page_size=200, status=status_filter).get("tasks") or []
            for item in remaining:
                rid = item.get("runId")
                if not rid or queue.stop(rid):
                    if rid:
                        stopped_ids.add(rid)
                    continue
                try:
                    store.finalize_task_run(
                        rid,
                        rule_id=item["ruleId"],
                        status="stopped",
                        duration_ms=0.0,
                        traces=[],
                        datasets={},
                    )
                    stopped_ids.add(rid)
                except Exception:
                    pass
        return {"stoppedCount": len(stopped_ids)}

    @router.post("/tasks/{run_id}/stop")
    async def stop_task_run(run_id: str) -> dict[str, Any]:
        stopping = queue.stop(run_id)
        if stopping:
            events.publish("tasks", "stop_requested", entity_id=run_id)
        return {"stopping": stopping}

    @router.post("/tasks/{run_id}/pause")
    async def pause_task_run(run_id: str) -> dict[str, bool]:
        if queue.is_code_flow_task(run_id):
            raise HTTPException(status_code=400, detail="代码流不支持暂停，请使用停止任务。")
        try:
            task_rec = store.get_task(run_id)
            if task_rec.get("flowKind") == "code":
                raise HTTPException(status_code=400, detail="代码流不支持暂停，请使用停止任务。")
        except KeyError:
            pass
        if not queue.pause(run_id):
            raise HTTPException(status_code=409, detail="任务已结束或当前无法暂停。")
        events.publish("tasks", "paused", entity_id=run_id)
        return {"accepted": True}

    @router.post("/tasks/{run_id}/resume")
    async def resume_task_run(run_id: str) -> dict[str, bool]:
        if not queue.resume(run_id):
            raise HTTPException(status_code=409, detail="任务已结束或当前无需继续。")
        events.publish("tasks", "resumed", entity_id=run_id)
        return {"accepted": True}

    @router.delete("/tasks/{run_id}")
    async def delete_task_run(run_id: str) -> dict[str, str]:
        try:
            if not store.delete_task(run_id):
                raise HTTPException(status_code=409, detail="请先取消排队或中断任务，再删除该记录。")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该任务执行记录。") from exc
        events.publish("tasks", "deleted", entity_id=run_id)
        return {"deleted": run_id}

    def _prepare_schedule_payload(req: ScheduleUpsertRequest) -> dict[str, Any]:
        if req.workflow is not None:
            wf = {**req.workflow, "id": req.ruleId}
            rule = save_workflow(wf, None)
        else:
            try:
                rule = store.get_rule(req.ruleId)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="找不到关联的采集流程。") from exc

        runtime_id = req.runtimeId or None
        if runtime_id is not None:
            try:
                store.get_runtime(runtime_id)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="所选浏览器运行环境不存在。") from exc

        try:
            pm, pid, _pname = _resolve_dispatch_proxy(store, req.proxyMode, req.proxyId)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            if is_code_flow_workflow(rule["workflow"]):
                validate_code_flow_inputs(rule["workflow"], req.inputs)
            else:
                workflow = GFlowWorkflow.model_validate(rule["workflow"])
                for field in workflow.inputs:
                    value = req.inputs.get(field.name, field.default)
                    if field.required and isinstance(value, str) and not value.strip():
                        value = None
                    validate_output(value, field, field.name)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="流程结构无效，请在编排器检查后再配置计划。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        try:
            normalized_config = normalize_schedule_config(req.mode, req.config, timezone_name=req.timezone)
            preview = compute_preview_runs(req.mode, normalized_config, timezone_name=req.timezone, count=5)
            next_dt = (
                compute_next_run(req.mode, normalized_config, timezone_name=req.timezone, apply_jitter=True)
                if req.enabled
                else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if req.enabled and next_dt is None:
            raise HTTPException(status_code=422, detail="计划任务的下一次触发时间已过，请调整时间范围后再启用。")

        summary = preview["summary"]
        name = (req.name or "").strip() or f"{rule['name']} · {summary}"
        if len(name) > 120:
            name = name[:117] + "..."
        return {
            "name": name,
            "rule_id": rule["id"],
            "enabled": req.enabled,
            "status": "active" if req.enabled else "paused",
            "mode": req.mode,
            "config": normalized_config,
            "summary": summary,
            "timezone_name": req.timezone or "local",
            "runtime_id": runtime_id,
            "inputs": req.inputs,
            "headless": req.headless,
            "overlap_policy": req.overlapPolicy,
            "misfire_policy": req.misfirePolicy,
            "misfire_grace_sec": req.misfireGraceSec,
            "next_run_at": _to_utc_iso(next_dt) if next_dt is not None else None,
            "created_by": req.createdBy or "user",
            "proxy_mode": pm,
            "proxy_id": pid,
            "previewRuns": preview["nextRuns"],
        }

    @router.post("/schedules/preview")
    async def preview_schedule(req: SchedulePreviewRequest) -> dict[str, Any]:
        try:
            return compute_preview_runs(req.mode, req.config, timezone_name=req.timezone, count=req.count)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/schedules")
    async def list_schedules(
        rule_id: str | None = None,
        status: Literal["all", "active", "paused", "completed", "missed"] | None = None,
        q: str = Query("", max_length=200),
    ) -> dict[str, Any]:
        data = store.list_schedules(rule_id=rule_id, status=status, query=q)
        data["missedSchedules"] = store.list_missed_alerts()
        return data

    @router.get("/schedules/{schedule_id}")
    async def get_schedule(schedule_id: str) -> dict[str, Any]:
        try:
            return store.get_schedule(schedule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的计划任务。") from exc

    @router.post("/schedules", status_code=201)
    async def create_schedule(req: ScheduleUpsertRequest, response: Response) -> dict[str, Any]:
        clean_ikey = (req.idempotencyKey or "").strip() or None
        if clean_ikey is not None:
            existing = store.get_schedule_by_idempotency_key(clean_ikey)
            if existing is not None:
                response.status_code = 200
                return {**existing, "deduplicated": True}
        prepared = _prepare_schedule_payload(req)
        preview_runs = prepared.pop("previewRuns")
        if clean_ikey is not None:
            prepared["idempotency_key"] = clean_ikey
        created = store.create_schedule(**prepared)
        deduplicated = bool(created.get("deduplicated"))
        if deduplicated:
            response.status_code = 200
            return {**created, "deduplicated": True}
        if scheduler is not None:
            scheduler.notify()
        events.publish("schedules", "created", entity_id=created["id"])
        return {**created, "deduplicated": False, "previewRuns": preview_runs}

    @router.put("/schedules/{schedule_id}")
    async def update_schedule(schedule_id: str, req: ScheduleUpsertRequest) -> dict[str, Any]:
        prepared = _prepare_schedule_payload(req)
        preview_runs = prepared.pop("previewRuns")
        prepared.pop("created_by", None)
        try:
            updated = store.update_schedule(schedule_id, **prepared)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的计划任务。") from exc
        if scheduler is not None:
            scheduler.notify()
        events.publish("schedules", "updated", entity_id=schedule_id)
        return {**updated, "previewRuns": preview_runs}

    @router.patch("/schedules/{schedule_id}/enabled")
    async def set_schedule_enabled(schedule_id: str, req: ScheduleEnabledRequest) -> dict[str, Any]:
        try:
            current = store.get_schedule(schedule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的计划任务。") from exc

        if req.enabled:
            try:
                anchor = _parse_dt(current["createdAt"], _resolve_tz(current.get("timezone")))
            except Exception:
                anchor = None
            try:
                next_dt = compute_next_run(
                    current["mode"],
                    current["config"],
                    timezone_name=current.get("timezone") or "local",
                    anchor=anchor,
                    apply_jitter=True,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if next_dt is None:
                raise HTTPException(status_code=422, detail="该计划任务的触发时间已过期，请编辑时间配置后再启用。")
            updated = store.set_schedule_enabled(
                schedule_id,
                True,
                status="active",
                next_run_at=_to_utc_iso(next_dt),
            )
        else:
            updated = store.set_schedule_enabled(
                schedule_id,
                False,
                status="paused",
                next_run_at=None,
            )

        if scheduler is not None:
            scheduler.notify()
        events.publish("schedules", "toggled", entity_id=schedule_id, meta={"enabled": req.enabled})
        return updated

    @router.post("/schedules/{schedule_id}/run-now", status_code=202)
    async def run_schedule_now(schedule_id: str) -> dict[str, Any]:
        if scheduler is None or not queue.accepting:
            raise HTTPException(status_code=503, detail="任务调度器暂时不可用，请稍后重试。")
        try:
            return await scheduler.trigger_now(schedule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的计划任务。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.post("/schedules/missed/run", status_code=202)
    async def run_missed_schedules(req: MissedScheduleActionRequest) -> dict[str, Any]:
        if scheduler is None or not queue.accepting:
            raise HTTPException(status_code=503, detail="任务调度器暂时不可用，请稍后重试。")
        alerts = store.list_missed_alerts()
        if req.scheduleIds is not None:
            target_set = set(req.scheduleIds)
            targets = [item for item in alerts if item["scheduleId"] in target_set]
        else:
            targets = alerts

        dispatched: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for item in targets:
            sid = item["scheduleId"]
            try:
                res = await scheduler.trigger_now(sid)
                task = res["task"]
                dispatched.append(
                    {
                        "scheduleId": sid,
                        "scheduleName": item["scheduleName"],
                        "runId": task["runId"],
                    }
                )
            except (KeyError, ValueError, RuntimeError) as exc:
                errors.append({"scheduleId": sid, "error": str(exc)})
        return {
            "dispatched": dispatched,
            "errors": errors,
            "missedSchedules": store.list_missed_alerts(),
        }

    @router.post("/schedules/missed/dismiss")
    async def dismiss_missed_schedules(req: MissedScheduleActionRequest) -> dict[str, Any]:
        dismissed = store.dismiss_missed_alerts(req.scheduleIds)
        return {
            "dismissed": dismissed,
            "missedSchedules": store.list_missed_alerts(),
        }

    @router.delete("/schedules/{schedule_id}")
    async def delete_schedule(schedule_id: str) -> dict[str, str]:
        if not store.delete_schedule(schedule_id):
            raise HTTPException(status_code=404, detail="找不到要删除的计划任务。")
        if scheduler is not None:
            scheduler.notify()
        events.publish("schedules", "deleted", entity_id=schedule_id)
        return {"deleted": schedule_id}

    @router.get("/runtimes")
    async def list_runtimes() -> dict[str, Any]:
        await asyncio.to_thread(store.refresh_browser_installations)
        return {"runtimes": store.list_runtimes()}

    @router.put("/runtimes/{runtime_id}")
    async def update_runtime(runtime_id: str, req: RuntimeUpdateRequest) -> dict[str, Any]:
        try:
            patch = {k: v for k, v in req.model_dump().items() if v is not None}
            return store.update_runtime(runtime_id, patch)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的运行环境。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/runtimes/{runtime_id}/default")
    async def set_default_runtime(runtime_id: str) -> dict[str, Any]:
        try:
            runtimes = store.set_default_runtime(runtime_id)
            active = next((r for r in runtimes if r["isDefault"]), runtimes[0])
            return {"runtimes": runtimes, "activeRuntime": active}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的运行环境。") from exc

    @router.post("/runtimes/{runtime_id}/probe")
    async def probe_single_runtime(runtime_id: str, req: RuntimeProbeRequest | None = None) -> dict[str, Any]:
        try:
            await asyncio.to_thread(store.refresh_browser_installations)
            return await store.probe_runtime(
                runtime_id,
                live_launch=bool(req and req.liveLaunch),
                pool=browsers,
                extension_hub=ext_hub,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到指定的运行环境。") from exc

    @router.post("/runtimes/probe-all")
    async def probe_all_runtimes(req: RuntimeProbeRequest | None = None) -> dict[str, Any]:
        live_launch = True if req is None else bool(req.liveLaunch)
        await asyncio.to_thread(store.refresh_browser_installations)
        runtimes = store.list_runtimes()

        async def _probe_one(rt: dict[str, Any]) -> None:
            use_live = live_launch
            if rt.get("kind") == "extension-bridge" and use_live:
                ext_cfg = rt.get("extensionConfig") if isinstance(rt.get("extensionConfig"), dict) else {}
                if ext_hub.pick_client(str(ext_cfg.get("targetBrowser") or "auto")) is None:
                    use_live = False
            await store.probe_runtime(rt["id"], live_launch=use_live, pool=browsers, extension_hub=ext_hub)

        await asyncio.gather(*(_probe_one(rt) for rt in runtimes))
        return {"runtimes": store.list_runtimes()}

    @router.websocket("/ws/extension")
    async def extension_bridge_ws(websocket: WebSocket) -> None:
        await ext_hub.handle_websocket(websocket)

    @router.get("/extension/wake", response_class=HTMLResponse)
    async def extension_wake_page(
        request: Request,
        token: str = "",
        runtimeId: str = "rt_extension_bridge",
        lang: str = "",
    ) -> HTMLResponse:
        if request.url.port:
            ext_hub.set_listen_port(request.url.port)
        port = request.url.port or ext_hub.listen_port or 8765
        effective_lang = _resolve_wake_lang(lang, request.headers.get("accept-language"))
        return HTMLResponse(
            ext_hub.render_wake_html(
                wake_token=token,
                port=port,
                runtime_id=runtimeId or "rt_extension_bridge",
                lang=effective_lang,
            )
        )

    @router.get("/extension/status")
    async def extension_bridge_status(request: Request) -> dict[str, Any]:
        if ext_hub.listen_port is None and request.url.port:
            ext_hub.set_listen_port(request.url.port)
        return ext_hub.status_snapshot()

    @router.post("/extension/pair")
    async def pair_extension(request: Request, req: ExtensionPairRequest | None = None) -> dict[str, Any]:
        if ext_hub.listen_port is None and request.url.port:
            ext_hub.set_listen_port(request.url.port)
        rt_id = req.runtimeId if req and req.runtimeId else "rt_extension_bridge"
        rt_cfg: dict[str, Any] = {}
        exe_path = ""
        try:
            rt = store.get_runtime(rt_id)
            if isinstance(rt.get("extensionConfig"), dict):
                rt_cfg = rt["extensionConfig"]
            exe_path = str(rt.get("executablePath") or "").strip()
        except KeyError:
            pass
        target_browser = req.targetBrowser if (req and req.targetBrowser is not None) else str(rt_cfg.get("targetBrowser") or "auto")
        profile_dir = req.profileDirectory if (req and req.profileDirectory is not None) else str(rt_cfg.get("profileDirectory") or "")
        executable = req.executablePath if (req and req.executablePath is not None) else (exe_path or None)
        try:
            return await ext_hub.trigger_one_click_pair(
                target_browser=target_browser,
                profile_directory=profile_dir,
                executable_path=executable,
                runtime_id=rt_id,
                port_override=ext_hub.listen_port or request.url.port,
                lang=req.lang if req else None,
            )
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/extension/open-folder")
    async def open_extension_folder() -> dict[str, Any]:
        target = ext_hub.extension_dir
        if not target.is_dir():
            raise HTTPException(status_code=404, detail="找不到内置扩展目录。")
        try:
            if sys.platform == "win32" and hasattr(os, "startfile"):
                os.startfile(str(target))
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"打开扩展目录失败: {exc}") from exc
        return {"ok": True, "path": str(target)}

    @router.post("/extension/disconnect")
    async def disconnect_extension_tabs(req: ExtensionDisconnectRequest | None = None) -> dict[str, Any]:
        await ext_hub.disconnect_all(close_owned=bool(req and req.closeOwned))
        return {"ok": True}

    def _require_cloak_runtime(runtime_id: str) -> None:
        if runtime_id != "rt_cloakbrowser":
            raise HTTPException(status_code=400, detail="仅 CloakBrowser 支持自动安装。")

    def _on_cloak_installed(_executable_path: str) -> None:
        store.clear_stale_executable_path("rt_cloakbrowser")
        store.refresh_browser_installations()

    @router.get("/runtimes/{runtime_id}/install")
    async def get_runtime_install_status(runtime_id: str) -> dict[str, Any]:
        _require_cloak_runtime(runtime_id)
        return installer.snapshot()

    @router.post("/runtimes/{runtime_id}/install")
    async def start_runtime_install(runtime_id: str) -> dict[str, Any]:
        _require_cloak_runtime(runtime_id)
        return installer.start(on_complete=_on_cloak_installed)

    @router.delete("/runtimes/{runtime_id}/install")
    async def cancel_runtime_install(runtime_id: str) -> dict[str, Any]:
        _require_cloak_runtime(runtime_id)
        return installer.cancel()

    @router.post("/runtimes/{runtime_id}/reset-seed")
    async def reset_runtime_persistent_seed(runtime_id: str) -> dict[str, Any]:
        if runtime_id != "rt_cloakbrowser":
            raise HTTPException(status_code=400, detail="仅 CloakBrowser 支持持久设备指纹种子管理。")
        rt = store.get_runtime(runtime_id)
        udd = str(rt.get("userDataDir") or "").strip()
        if not udd:
            raise HTTPException(status_code=422, detail="请先配置 CloakBrowser 的浏览器数据目录。")
        seed = await asyncio.to_thread(reset_profile_seed, Path(udd).expanduser())
        return {"seed": seed, "runtime": store.get_runtime(runtime_id)}

    @router.get("/geoip/status")
    async def get_geoip_status() -> dict[str, Any]:
        return geoip_mgr.snapshot()

    @router.post("/geoip/download")
    async def start_geoip_download() -> dict[str, Any]:
        return geoip_mgr.start_download()

    @router.delete("/geoip/download")
    async def cancel_geoip_download() -> dict[str, Any]:
        return geoip_mgr.cancel()

    @router.delete("/geoip/database")
    async def delete_geoip_database() -> dict[str, Any]:
        try:
            return geoip_mgr.delete()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # ── Storage Engine & Connector Profiles ──────────────────────────────────

    @router.get("/storage")
    async def get_storage_status() -> dict[str, Any]:
        return store.storage_status()

    @router.post("/storage/test")
    async def test_storage_connection(req: StorageConfigRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                DatabaseAdapter.test_connection,
                req.model_dump(exclude={"migrateData"}),
                store.data_dir,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/storage")
    async def update_storage_engine(req: StorageConfigRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                store.reconfigure_storage,
                req.model_dump(exclude={"migrateData"}),
                migrate_data=req.migrateData,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/output-targets")
    async def list_output_targets(kind: str | None = Query(default=None)) -> dict[str, Any]:
        return {"targets": store.list_output_targets(kind=kind)}

    @router.post("/output-targets", status_code=201)
    async def create_output_target(req: OutputTargetSaveRequest) -> dict[str, Any]:
        try:
            target = store.create_output_target(
                name=req.name,
                kind=req.kind,
                config=req.config,
                is_default=req.isDefault,
            )
            return {"target": target}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.put("/output-targets/{target_id}")
    async def update_output_target(target_id: str, req: OutputTargetUpdateRequest) -> dict[str, Any]:
        try:
            target = store.update_output_target(
                target_id,
                name=req.name,
                config=req.config,
                is_default=req.isDefault,
            )
            return {"target": target}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/output-targets/{target_id}")
    async def delete_output_target(target_id: str) -> dict[str, Any]:
        if not store.delete_output_target(target_id):
            raise HTTPException(status_code=404, detail=f"未找到输出连接器 '{target_id}'。")
        return {"deleted": True, "id": target_id}

    @router.post("/output-targets/test")
    async def test_output_target_profile(req: OutputTargetTestRequest) -> dict[str, Any]:
        try:
            existing_cfg: dict[str, Any] | None = None
            if req.targetId:
                saved = store.get_output_target(req.targetId, include_secrets=True)
                if saved["kind"] != req.kind:
                    raise ValueError("连接器类型与已保存配置不一致。")
                existing_cfg = saved["config"]
            cfg = store._normalize_output_target_config(req.kind, req.config, existing=existing_cfg)
            return await test_output_target(req.kind, cfg)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ── Data Center ──────────────────────────────────────────────────────────

    @router.get("/data/records")
    async def list_data_records(
        query: str = Query(default=""),
        ruleId: str | None = Query(default=None),
        datasetName: str | None = Query(default=None),
        runId: str | None = Query(default=None),
        triggerSource: str | None = Query(default=None),
        hasDeliveryError: bool | None = Query(default=None),
        dateFrom: str | None = Query(default=None),
        dateTo: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            store.query_emitted_records,
            query=query,
            rule_id=ruleId,
            dataset_name=datasetName,
            run_id=runId,
            trigger_source=triggerSource,
            has_delivery_error=hasDeliveryError,
            date_from=dateFrom,
            date_to=dateTo,
            limit=limit,
            offset=offset,
        )

    @router.get("/data/records/{record_id}")
    async def get_data_record(record_id: str) -> dict[str, Any]:
        try:
            return {"record": store.get_emitted_record(record_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/data/records/export")
    async def export_data_records(req: DataRecordsExportRequest) -> Response:
        records = store.select_emitted_records(
            record_ids=req.ids,
            query=req.query,
            rule_id=req.ruleId,
            dataset_name=req.datasetName,
            run_id=req.runId,
            trigger_source=req.triggerSource,
            has_delivery_error=req.hasDeliveryError,
            date_from=req.dateFrom,
            date_to=req.dateTo,
        )
        if not records:
            raise HTTPException(status_code=400, detail="没有可导出的采集数据。")

        ext = req.format
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ds_part = re.sub(r"[^a-zA-Z0-9_-]+", "_", (req.datasetName or "geefox_data"))[:32].strip("_") or "geefox_data"
        ascii_filename = f"{ds_part}_{stamp}.{ext}"
        utf8_filename = f"{(req.datasetName or 'geefox_data')}_{stamp}.{ext}".replace("/", "_").replace("\\", "_")

        if ext in ("json", "jsonl"):
            export_items = [
                {
                    "id": r["id"],
                    "ruleId": r["ruleId"],
                    "ruleName": r["ruleName"],
                    "datasetName": r["datasetName"],
                    "runId": r["runId"],
                    "triggerSource": r["triggerSource"],
                    "emittedAt": r["emittedAt"],
                    "payload": r["payload"],
                }
                for r in records
            ]
            if ext == "jsonl":
                content = "\n".join(json.dumps(item, ensure_ascii=False, default=str) for item in export_items).encode("utf-8")
                mime = "application/x-ndjson; charset=utf-8"
            else:
                content = json.dumps(export_items, ensure_ascii=False, indent=2, default=str).encode("utf-8")
                mime = "application/json; charset=utf-8"
        else:
            def _cell_str(v: Any) -> str:
                if v is None:
                    return ""
                if isinstance(v, (dict, list)):
                    raw_s = json.dumps(v, ensure_ascii=False, default=str)
                else:
                    raw_s = str(v)
                return _ILLEGAL_XLSX_RE.sub("", raw_s)

            if ext == "csv":
                payload_cols, meta_cols = _build_tabular_columns(records)
                headers = [*payload_cols, *meta_cols]
                buf = io.StringIO()
                writer = csv.DictWriter(buf, fieldnames=headers)
                writer.writeheader()
                for r in records:
                    p = r.get("payload")
                    row_dict: dict[str, Any] = {}
                    if isinstance(p, dict):
                        for c in payload_cols:
                            if c == "value" and c not in p:
                                row_dict[c] = ""
                            else:
                                v = p.get(c)
                                row_dict[c] = json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v
                    else:
                        row_dict["value"] = json.dumps(p, ensure_ascii=False, default=str) if isinstance(p, (dict, list)) else p
                    if "_dataset" in meta_cols:
                        row_dict["_dataset"] = r["datasetName"]
                    if "_ruleName" in meta_cols:
                        row_dict["_ruleName"] = r["ruleName"]
                    if "_runId" in meta_cols:
                        row_dict["_runId"] = r["runId"]
                    if "_emittedAt" in meta_cols:
                        row_dict["_emittedAt"] = r["emittedAt"]
                    writer.writerow(row_dict)
                content = buf.getvalue().encode("utf-8-sig")
                mime = "text/csv; charset=utf-8"
            else:
                from openpyxl import Workbook

                grouped: dict[str, list[dict[str, Any]]] = {}
                for r in records:
                    ds_key = str(r.get("datasetName") or "").strip() or "default"
                    grouped.setdefault(ds_key, []).append(r)

                wb = Workbook(write_only=True)
                used_titles: set[str] = set()
                for ds_name, group_rows in grouped.items():
                    group_payload_cols, group_meta_cols = _build_tabular_columns(group_rows)
                    group_headers = [*group_payload_cols, *group_meta_cols]
                    ws = wb.create_sheet(title=_sanitize_excel_sheet_title(ds_name, used_titles))
                    ws.append([_ILLEGAL_XLSX_RE.sub("", h) for h in group_headers])
                    for r in group_rows:
                        p = r.get("payload")
                        vals: list[Any] = []
                        for c in group_payload_cols:
                            if isinstance(p, dict):
                                v = p.get(c)
                            elif c == "value":
                                v = p
                            else:
                                v = None
                            if v is None or isinstance(v, (int, float, bool)):
                                vals.append(v)
                            else:
                                vals.append(_cell_str(v))
                        for mc in group_meta_cols:
                            if mc == "_dataset":
                                vals.append(_cell_str(r["datasetName"]))
                            elif mc == "_ruleName":
                                vals.append(_cell_str(r["ruleName"]))
                            elif mc == "_runId":
                                vals.append(_cell_str(r["runId"]))
                            elif mc == "_emittedAt":
                                vals.append(_cell_str(r["emittedAt"]))
                        ws.append(vals)
                out_buf = io.BytesIO()
                wb.save(out_buf)
                content = out_buf.getvalue()
                mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                sheet_count = len(grouped)

        resp_headers = {
            "Content-Disposition": f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quote(utf8_filename)}',
            "X-Export-Count": str(len(records)),
        }
        if ext == "xlsx":
            resp_headers["X-Export-Sheets"] = str(sheet_count)

        return Response(
            content=content,
            media_type=mime,
            headers=resp_headers,
        )

    @router.post("/data/records/delete")
    async def delete_data_records(req: DataRecordsDeleteRequest) -> dict[str, Any]:
        max_snapshot = 50000
        records = store.select_emitted_records(
            record_ids=req.ids,
            query=req.query,
            rule_id=req.ruleId,
            dataset_name=req.datasetName,
            run_id=req.runId,
            trigger_source=req.triggerSource,
            has_delivery_error=req.hasDeliveryError,
            date_from=req.dateFrom,
            date_to=req.dateTo,
            max_rows=max_snapshot,
        )
        if not records:
            return {
                "deleted": 0,
                "cacheDeleted": 0,
                "cacheAttempted": 0,
                "cacheErrors": [],
                "stats": (await asyncio.to_thread(store.emitted_data_summary))["stats"],
            }

        if req.ids is None and len(records) >= max_snapshot:
            deleted = store.delete_emitted_records(
                query=req.query,
                rule_id=req.ruleId,
                dataset_name=req.datasetName,
                run_id=req.runId,
                trigger_source=req.triggerSource,
                has_delivery_error=req.hasDeliveryError,
                date_from=req.dateFrom,
                date_to=req.dateTo,
            )
        else:
            deleted = store.delete_emitted_records(record_ids=[str(r["id"]) for r in records])

        cache_res: dict[str, Any] = {"attempted": 0, "deleted": 0, "errors": []}
        if req.deleteCache and node_manager is not None:
            all_refs: list[dict[str, Any]] = []
            rules_cache: dict[str, dict[str, Any] | None] = {}
            for rec in records:
                stored_refs = rec.get("cacheRefs") or []
                if stored_refs:
                    all_refs.extend(stored_refs)
                    continue
                rid = str(rec.get("ruleId") or "").strip()
                if not rid:
                    continue
                if rid not in rules_cache:
                    try:
                        rules_cache[rid] = store.get_rule(rid)
                    except KeyError:
                        rules_cache[rid] = None
                rule_rec = rules_cache[rid]
                wf = (rule_rec or {}).get("workflow") if isinstance(rule_rec, dict) else None
                if isinstance(wf, dict):
                    all_refs.extend(derive_cache_refs_from_workflow(wf, rec.get("payload"), node_manager))
            if all_refs:
                cache_res = await delete_cache_refs(node_manager, all_refs)

        events.publish("data", "deleted", meta={"deleted": deleted})
        return {
            "deleted": deleted,
            "cacheDeleted": int(cache_res.get("deleted") or 0),
            "cacheAttempted": int(cache_res.get("attempted") or 0),
            "cacheErrors": list(cache_res.get("errors") or []),
            "stats": (await asyncio.to_thread(store.emitted_data_summary, force_refresh=True))["stats"],
        }

    @router.post("/data/records/redeliver")
    async def redeliver_data_records(req: DataRecordsRedeliverRequest) -> dict[str, Any]:
        try:
            profile = store.get_output_target(req.targetId, include_secrets=True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        records = store.select_emitted_records(
            record_ids=req.ids,
            query=req.query,
            rule_id=req.ruleId,
            dataset_name=req.datasetName,
            run_id=req.runId,
            trigger_source=req.triggerSource,
            has_delivery_error=req.hasDeliveryError,
            date_from=req.dateFrom,
            date_to=req.dateTo,
            max_rows=5000,
        )
        if not records:
            raise HTTPException(status_code=400, detail="没有符合条件的待补推数据。")

        groups: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = {}
        for rec in records:
            key = (
                str(rec["ruleId"]),
                str(rec["ruleName"]),
                str(rec["datasetName"]),
                str(rec["runId"]),
                str(rec["nodeId"]),
            )
            groups.setdefault(key, []).append(rec)

        succeeded = 0
        failed = 0
        summary_receipts: list[dict[str, Any]] = []
        for (rule_id, rule_name, dataset_name, run_id, node_id), grp in groups.items():
            ctx = _make_emit_context(
                store,
                run_id=run_id,
                rule_id=rule_id,
                rule_name=rule_name,
                schedule_id=grp[0].get("scheduleId"),
                trigger_source=grp[0].get("triggerSource") or "manual",
            )
            receipt = await deliver_to_profile(
                profile,
                [item["payload"] for item in grp],
                context=ctx,
                run_id=run_id,
                dataset_name=dataset_name,
                node_id=node_id,
                overrides=req.overrides,
                delivery_mode=req.deliveryMode,
                wrap_envelope=req.wrapEnvelope,
            )
            summary_receipts.append(receipt)
            is_ok = receipt.get("status") == "ok"
            if is_ok:
                succeeded += len(grp)
            else:
                failed += len(grp)
            per_rec_receipt = {
                **receipt,
                "count": 1 if is_ok else 0,
                "redelivery": True,
            }
            for item in grp:
                store.append_record_delivery(item["id"], per_rec_receipt)

        events.publish("data", "redelivered", meta={"attempted": len(records), "succeeded": succeeded, "failed": failed})
        return {
            "attempted": len(records),
            "succeeded": succeeded,
            "failed": failed,
            "receipts": summary_receipts,
        }

    # ── Proxy Network Profiles ────────────────────────────────────────────────

    @router.get("/proxies")
    async def list_proxies(
        enabledOnly: bool = False,
        groupName: str | None = None,
        q: str = Query("", max_length=200),
    ) -> dict[str, Any]:
        return {
            "proxies": _list_proxies_with_status(
                enabled_only=enabledOnly,
                group_name=groupName,
                query=q,
            )
        }

    @router.post("/proxies", status_code=201)
    async def create_proxy(req: ProxySaveRequest) -> dict[str, Any]:
        try:
            proxy = store.create_proxy(
                name=req.name,
                protocol=req.protocol,
                host=req.host,
                port=req.port,
                username=req.username,
                password="" if req.clearPassword else (req.password or ""),
                bypass=req.bypass,
                group_name=req.groupName,
                enabled=req.enabled,
                is_default=req.isDefault,
                source_type=req.sourceType,
                provider_kind=req.providerKind,
                pool_config=req.poolConfig,
                provider_secrets=req.providerSecrets,
                clear_provider_secrets=req.clearProviderSecrets,
            )
            return {
                "proxy": _attach_pool_status(proxy),
                "proxies": _list_proxies_with_status(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/proxies/import", status_code=201)
    async def import_proxies(req: ProxyImportRequest) -> dict[str, Any]:
        try:
            res = store.bulk_create_proxies(
                req.text,
                default_protocol=req.defaultProtocol,
                group_name=req.groupName,
                enabled=req.enabled,
            )
            res["proxies"] = _list_proxies_with_status()
            return res
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/proxies/test")
    async def test_proxy_draft(req: ProxyTestRequest) -> dict[str, Any]:
        try:
            saved: dict[str, Any] | None = None
            if req.proxyId:
                try:
                    saved = store.get_proxy(req.proxyId, include_secrets=True)
                except KeyError as exc:
                    raise HTTPException(status_code=404, detail=f"找不到代理网络 '{req.proxyId}'。") from exc

            eff_source = (
                normalize_proxy_source_type(req.sourceType)
                if req.sourceType is not None
                else (str(saved.get("sourceType") or "static") if saved is not None else "static")
            )

            if eff_source == "dynamic_pool":
                existing_pw = str(saved.get("password") or "") if saved is not None else ""
                pw = "" if req.clearPassword else (req.password if req.password not in (None, "") else existing_pw)
                existing_psec = (
                    dict(saved.get("providerSecrets") or {})
                    if saved is not None and isinstance(saved.get("providerSecrets"), dict)
                    else {}
                )
                merged_psec = dict(existing_psec)
                for ck in req.clearProviderSecrets or ():
                    ck_s = str(ck or "").strip()
                    if ck_s in ("*", "__all__", "all"):
                        merged_psec.clear()
                        break
                    merged_psec.pop(ck_s, None)
                for sk, sv in (req.providerSecrets or {}).items():
                    k = str(sk or "").strip()
                    if not k or sv is None:
                        continue
                    v_s = str(sv)
                    if v_s != "" and not is_masked_placeholder(v_s):
                        merged_psec[k] = v_s
                provider_kind = str(req.providerKind or (saved.get("providerKind") if saved else "") or "").strip().lower()
                existing_cfg = (
                    dict(saved.get("poolConfig") or {})
                    if saved is not None and saved.get("providerKind") == provider_kind
                    else {}
                )
                merged_cfg_raw = {**existing_cfg, **(req.poolConfig or {})}
                if provider_kind == "kdl_dps" and req.protocol is not None and "kdlPt" not in (req.poolConfig or {}):
                    merged_cfg_raw.pop("kdlPt", None)
                eff_proto, norm_cfg = normalize_dynamic_pool_config(
                    provider_kind,
                    merged_cfg_raw,
                    protocol=req.protocol or (saved.get("protocol") if saved and saved.get("providerKind") == provider_kind else None),
                )
                draft_profile = {
                    "id": saved["id"] if saved is not None else "",
                    "name": (saved.get("name") if saved else "") or provider_kind,
                    "sourceType": "dynamic_pool",
                    "providerKind": provider_kind,
                    "protocol": eff_proto,
                    "host": "",
                    "port": 0,
                    "username": req.username.strip() if req.username else (str(saved.get("username") or "") if saved else ""),
                    "password": pw,
                    "bypass": req.bypass.strip() if req.bypass else (str(saved.get("bypass") or "") if saved else ""),
                    "poolConfig": norm_cfg,
                    "providerSecrets": merged_psec,
                }
                result = await _probe_proxy_profile(draft_profile, ephemeral=True)
                return {"result": result}

            if req.rawLine and req.rawLine.strip():
                spec = parse_proxy_url(req.rawLine.strip(), default_protocol=req.protocol or "http")
            else:
                existing_pw = str(saved.get("password") or "") if saved is not None else ""
                pw = "" if req.clearPassword else (req.password if req.password not in (None, "") else existing_pw)
                host = req.host.strip()
                if not host or not (1 <= int(req.port) <= 65535):
                    raise ValueError("请填写有效的代理主机和端口（1–65535）。")
                spec = ProxySpec(
                    protocol=normalize_proxy_protocol(req.protocol or "http"),
                    host=host,
                    port=int(req.port),
                    username=req.username.strip(),
                    password=pw,
                )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = await test_proxy_egress(spec)
        if result.get("error"):
            result["error"] = sanitize_proxy_error(result["error"], spec=spec)
        return {"result": result}

    @router.post("/proxies/test-all")
    async def test_all_proxies() -> dict[str, Any]:
        saved_list = store.list_proxies(include_secrets=True)
        sem = asyncio.Semaphore(5)

        async def _probe(item: dict[str, Any]) -> None:
            async with sem:
                try:
                    res = await _probe_proxy_profile(item)
                except Exception as exc:
                    res = {"ok": False, "error": sanitize_proxy_error(exc, item), "checkedAt": utc_now_iso()}
                store.save_proxy_test_result(item["id"], res)

        await asyncio.gather(*(_probe(item) for item in saved_list), return_exceptions=True)
        return {"proxies": _list_proxies_with_status()}

    @router.post("/proxies/batch/enabled")
    async def batch_set_proxies_enabled(req: ProxyBatchEnabledRequest) -> dict[str, Any]:
        updated = store.bulk_set_proxies_enabled(req.ids, req.enabled)
        if not req.enabled:
            for pid in req.ids:
                proxy_pool.clear_pool(str(pid).strip())
        return {"updated": updated, "enabled": req.enabled, "proxies": _list_proxies_with_status()}

    @router.post("/proxies/batch/delete")
    async def batch_delete_proxies(req: ProxyBatchIdsRequest) -> dict[str, Any]:
        deleted = store.bulk_delete_proxies(req.ids)
        for pid in req.ids:
            proxy_pool.clear_pool(str(pid).strip(), drop_state=True)
        return {"deleted": deleted, "proxies": _list_proxies_with_status()}

    @router.post("/proxies/batch/test")
    async def batch_test_proxies(req: ProxyBatchIdsRequest) -> dict[str, Any]:
        id_set = {str(pid).strip() for pid in req.ids if str(pid).strip()}
        saved_list = [p for p in store.list_proxies(include_secrets=True) if p["id"] in id_set]
        sem = asyncio.Semaphore(5)
        ok_count = 0
        failed_count = 0

        async def _probe(item: dict[str, Any]) -> None:
            nonlocal ok_count, failed_count
            async with sem:
                try:
                    res = await _probe_proxy_profile(item)
                except Exception as exc:
                    res = {"ok": False, "error": sanitize_proxy_error(exc, item), "checkedAt": utc_now_iso()}
                store.save_proxy_test_result(item["id"], res)
                if res.get("ok"):
                    ok_count += 1
                else:
                    failed_count += 1

        await asyncio.gather(*(_probe(item) for item in saved_list), return_exceptions=True)
        return {
            "tested": len(saved_list),
            "okCount": ok_count,
            "failedCount": failed_count,
            "proxies": _list_proxies_with_status(),
        }

    @router.put("/proxies/{proxy_id}")
    async def update_proxy(proxy_id: str, req: ProxyUpdateRequest) -> dict[str, Any]:
        try:
            proxy = store.update_proxy(
                proxy_id,
                name=req.name,
                protocol=req.protocol,
                host=req.host,
                port=req.port,
                username=req.username,
                password=req.password,
                clear_password=req.clearPassword,
                bypass=req.bypass,
                group_name=req.groupName,
                enabled=req.enabled,
                is_default=req.isDefault,
                source_type=req.sourceType,
                provider_kind=req.providerKind,
                pool_config=req.poolConfig,
                provider_secrets=req.providerSecrets,
                clear_provider_secrets=req.clearProviderSecrets,
            )
            proxy_pool.clear_pool(proxy_id, drop_state=True)
            return {
                "proxy": _attach_pool_status(proxy),
                "proxies": _list_proxies_with_status(),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.delete("/proxies/{proxy_id}")
    async def delete_proxy(proxy_id: str) -> dict[str, Any]:
        if not store.delete_proxy(proxy_id):
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。")
        proxy_pool.clear_pool(proxy_id, drop_state=True)
        return {"deleted": True, "id": proxy_id, "proxies": _list_proxies_with_status()}

    @router.post("/proxies/{proxy_id}/default")
    async def set_default_proxy(proxy_id: str) -> dict[str, Any]:
        try:
            store.set_default_proxy(proxy_id)
            return {"proxies": _list_proxies_with_status()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。") from exc

    @router.post("/proxies/{proxy_id}/test")
    async def test_saved_proxy(proxy_id: str) -> dict[str, Any]:
        try:
            saved = store.get_proxy(proxy_id, include_secrets=True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。") from exc
        try:
            result = await _probe_proxy_profile(saved)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        updated = store.save_proxy_test_result(proxy_id, result)
        return {"proxy": _attach_pool_status(updated), "result": result}

    @router.post("/proxies/{proxy_id}/pool/refresh")
    async def refresh_proxy_pool(proxy_id: str) -> dict[str, Any]:
        try:
            saved = store.get_proxy(proxy_id, include_secrets=True)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。") from exc
        if str(saved.get("sourceType") or "static") != "dynamic_pool":
            raise HTTPException(status_code=422, detail="仅动态代理池配置支持刷新池操作。")
        try:
            status = await proxy_pool.refresh_pool(saved)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=sanitize_proxy_error(exc, saved)) from exc
        public_proxy = _attach_pool_status(store.get_proxy(proxy_id))
        return {
            "proxy": public_proxy,
            "poolStatus": status,
            "proxies": _list_proxies_with_status(),
        }

    @router.post("/proxies/{proxy_id}/pool/clear")
    async def clear_proxy_pool(proxy_id: str) -> dict[str, Any]:
        try:
            saved = store.get_proxy(proxy_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"找不到代理网络 '{proxy_id}'。") from exc
        if str(saved.get("sourceType") or "static") != "dynamic_pool":
            raise HTTPException(status_code=422, detail="仅动态代理池配置支持清空池操作。")
        status = proxy_pool.clear_pool(proxy_id, pool_config=saved.get("poolConfig"))
        public_proxy = _attach_pool_status(saved)
        return {
            "proxy": public_proxy,
            "poolStatus": status,
            "proxies": _list_proxies_with_status(),
        }

    return router


def create_desktop_app(
    data_dir: str | Path | None = None,
    dist_dir: str | Path | None = None,
    report_boot_stage: Callable[[str], None] | None = None,
    listen_port: int | None = None,
    auth_mode: str | None = None,
    proxy_secret: str | None = None,
    listen_host: str | None = None,
) -> FastAPI:
    resolved_data = Path(data_dir or (APP_ROOT / "data")).resolve()
    auth = ReviewAuth(resolved_data, auth_mode, proxy_secret, listen_host)
    resolved_dist = Path(dist_dir or (APP_ROOT / "dist-web")).resolve()
    if report_boot_stage is not None:
        report_boot_stage("database")
    broadcaster = ChangeBroadcaster()
    store = DesktopStore(data_dir=resolved_data, report_boot_stage=report_boot_stage)
    store.set_change_callback(
        lambda topic, action, entity_id, meta: broadcaster.publish(
            topic,
            action,
            entity_id=entity_id,
            meta=meta,
        )
    )

    if report_boot_stage is not None:
        report_boot_stage("actuator")
    cleanup_stale_ephemeral_profiles(resolved_data)
    browsers = DesktopBrowserPool()
    extension_hub = ExtensionBridgeHub(store=store)
    extension_hub.set_listen_port(listen_port)
    cloak_installer = CloakBrowserInstaller()
    geoip_manager = GeoIpDbManager(resolved_data)
    dynamic_proxy_pool = DynamicProxyPoolManager(store=store)

    pi_service = ProductIntelService(data_dir=resolved_data, desktop_store=store)
    pi_service.set_change_callback(
        lambda topic, action, entity_id, meta: broadcaster.publish(
            topic,
            action,
            entity_id=entity_id,
            meta=meta,
        )
    )

    core_app = create_actuator_app(
        artifact_dir=str(resolved_data / "artifacts"),
        default_capture_step_screenshots=store.capture_step_screenshots,
        emit_context_factory=lambda wf, src: _make_emit_context(
            store,
            run_id=None,
            rule_id=wf.id,
            rule_name=wf.name,
            schedule_id=None,
            trigger_source=src,
            pi_service=pi_service,
        ),
        proxy_context_factory=lambda override=None: _make_proxy_context(
            store,
            override,
            dynamic_proxy_pool=dynamic_proxy_pool,
        ),
    )
    hub: SessionHub = core_app.state.hub
    bind_editor_runtime(hub, store, browsers, extension_hub=extension_hub)
    registry = core_app.state.registry
    node_manager = core_app.state.node_manager
    node_manager.product_intel_service = pi_service

    def _runtime_status_for_node_manager() -> dict[str, Any]:
        env_override = os.getenv("GEEFOX_CLOAKBROWSER_INSTALLED")
        try:
            cloak_rt = store.get_runtime("rt_cloakbrowser")
        except KeyError:
            cloak_rt = {}
        active_rt = store.get_runtime()
        if env_override is not None and env_override.strip() != "":
            installed = env_override.strip().lower() in ("1", "true", "yes", "on")
        else:
            installed = bool(
                (cloak_rt.get("installation") or {}).get("installed")
                or cloak_rt.get("connectionMode") == "connect"
            )
        return {
            "cloakbrowserInstalled": installed,
            "cloakbrowserActive": active_rt.get("kind") == "cloakbrowser",
            "activeRuntimeId": active_rt.get("id"),
            "activeRuntimeName": active_rt.get("name"),
        }

    node_manager.set_runtime_status_provider(_runtime_status_for_node_manager)
    queue_ref: list[DesktopTaskQueue] = []
    queue = DesktopTaskQueue(
        store,
        lambda execution: execute_desktop_task(
            execution,
            store,
            hub,
            registry,
            browsers,
            node_manager=node_manager,
            extension_hub=extension_hub,
            pi_service=pi_service,
            broadcaster=broadcaster,
            queue=queue_ref[0] if queue_ref else None,
            emit_hook_getter=lambda: getattr(core_app.state, "code_flow_emit_hook", None),
            dynamic_proxy_pool=dynamic_proxy_pool,
        ),
    )
    queue_ref.append(queue)
    scheduler = DesktopScheduler(store, queue, browsers)
    class _InternalMcpASGITransport(httpx.AsyncBaseTransport):
        """In-process ASGI transport carrying an unforgeable per-instance memory marker."""

        def __init__(self, target_app: Any, marker_key: str, marker_token: object) -> None:
            async def _marked_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
                marked_scope = dict(scope)
                marked_scope[marker_key] = marker_token
                await target_app(marked_scope, receive, send)

            self._inner = httpx.ASGITransport(app=_marked_app)

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return await self._inner.handle_async_request(request)

        async def aclose(self) -> None:
            await self._inner.aclose()

    mcp_client = ProductHubClient(
        base_url="http://product-hub.internal",
        transport=_InternalMcpASGITransport(core_app, INTERNAL_MCP_SCOPE_KEY, auth.internal_mcp_token),
        auto_csrf=False,
    )
    mcp_server = create_mcp_server(client=mcp_client, export_dir=resolved_data / "exports")
    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    core_lifespan = core_app.router.lifespan_context

    @asynccontextmanager
    async def desktop_lifespan(app: FastAPI):
        with own_task_queue(store.data_dir):
            unbind_runtime_hook = bind_desktop_runtime_hook(
                store.get_runtime,
                browsers,
                data_dir=store.data_dir,
                extension_hub=extension_hub,
            )
            store.recover_interrupted_tasks()
            pi_service.bind_event_loop(asyncio.get_running_loop())
            pi_service.v4.start()
            await asyncio.to_thread(pi_service.warm_review_caches)
            async with mcp_server.session_manager.run():
                async with core_lifespan(app):
                    queue.start()
                    scheduler.start()
                    try:
                        yield
                    finally:
                        unbind_runtime_hook()
                        cloak_installer.cancel()
                        geoip_manager.cancel()
                        await pi_service.close()
                        await scheduler.close()
                        await queue.close()
                        await extension_hub.close_all()
                        await browsers.close_all()

    core_app.router.lifespan_context = desktop_lifespan
    desktop_router = create_desktop_router(
        store=store,
        queue=queue,
        browsers=browsers,
        cloak_installer=cloak_installer,
        scheduler=scheduler,
        node_manager=node_manager,
        geoip_manager=geoip_manager,
        extension_hub=extension_hub,
        broadcaster=broadcaster,
        hub=hub,
        dynamic_proxy_pool=dynamic_proxy_pool,
        auth=auth,
    )
    core_app.include_router(desktop_router)
    core_app.include_router(create_product_intel_router(pi_service, desktop_store=store, auth=auth))
    core_app.include_router(create_plugin_router(APP_ROOT))
    core_app.mount("/mcp", mcp_http_app, name="mcp")

    @core_app.exception_handler(RuleVersionConflictError)
    async def _handle_rule_version_conflict(_request: Request, exc: RuleVersionConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "ruleId": exc.rule_id,
                "currentVersion": exc.current_version,
                "expectedVersion": exc.expected_version,
            },
        )
    core_app.state.desktop_store = store
    core_app.state.desktop_queue = queue
    core_app.state.dynamic_proxy_pool = dynamic_proxy_pool
    core_app.state.code_flow_emit_hook = None
    core_app.state.desktop_scheduler = scheduler
    core_app.state.extension_hub = extension_hub
    core_app.state.change_broadcaster = broadcaster
    core_app.state.product_intel_service = pi_service
    ws_cookie_auth = auth.ws
    core_app.state.ws_cookie_auth = ws_cookie_auth
    core_app.state.review_auth = auth
    core_app.state.internal_mcp_client = mcp_client

    @core_app.get("/_internal/auth/ws-cookie")
    async def verify_ws_session_cookie(request: Request) -> Response:
        auth_enabled = (request.headers.get("x-product-hub-auth-enabled") or "").strip()
        if auth_enabled == "0":
            return Response(status_code=204)
        origin = request.headers.get("x-original-origin") or request.headers.get("origin")
        host = request.headers.get("x-original-host") or request.headers.get("host")
        try:
            same_origin = is_same_origin(origin, host)
        except ValueError:
            same_origin = False
        if not same_origin:
            return Response(status_code=401)
        token = parse_cookie_value(request.headers.get("cookie"))
        if ws_cookie_auth.verify_token(token) is None:
            return Response(status_code=401)
        return Response(status_code=204)

    _EDITOR_SESSION_ACTIONS = frozenset({
        "step", "recon", "inspect-dom", "inspect-api", "test-locator",
        "interact", "screenshot", "picker", "element-info", "replay", "run", "proxy",
    })

    class PathRewriteMiddleware:
        def __init__(self, app_inner):
            self.app_inner = app_inner

        async def __call__(self, scope, receive, send):
            effective_send = send
            if scope["type"] in ("http", "websocket"):
                path = scope.get("path", "")
                if path.startswith("/api/actuator/"):
                    scope = dict(scope)
                    scope["path"] = path[len("/api/actuator"):]
                elif path == "/api/actuator":
                    scope = dict(scope)
                    scope["path"] = "/"
                elif path == "/mcp":
                    scope = dict(scope)
                    scope["path"] = "/mcp/"
                elif path.startswith("/ws/actuator/"):
                    scope = dict(scope)
                    scope["path"] = "/ws/" + path[len("/ws/actuator/"):]
                rewritten = scope.get("path", "")
                if scope["type"] == "http" and scope.get("method") in ("POST", "PUT") and (
                    rewritten == "/runs/stream"
                    or (
                        rewritten.startswith("/sessions/")
                        and rewritten.rstrip("/").rsplit("/", 1)[-1] in _EDITOR_SESSION_ACTIONS
                    )
                ):
                    token = _editor_run.set(True)
                    try:
                        await auth.dispatch(scope, receive, effective_send, self.app_inner)
                    finally:
                        _editor_run.reset(token)
                    return
                return await auth.dispatch(scope, receive, effective_send, self.app_inner)
            await self.app_inner(scope, receive, send)

    core_app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    core_app.add_middleware(PathRewriteMiddleware)

    # Serve compiled standalone Web UI from dist-web if built
    if resolved_dist.is_dir():
        assets_dir = resolved_dist / "assets"
        if assets_dir.is_dir():
            core_app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        if (resolved_dist / "logo.svg").is_file():
            @core_app.get("/logo.svg")
            async def serve_logo() -> FileResponse:
                return FileResponse(resolved_dist / "logo.svg")

        if (resolved_dist / "favicon.ico").is_file():
            @core_app.get("/favicon.ico")
            async def serve_favicon() -> FileResponse:
                return FileResponse(resolved_dist / "favicon.ico")

        @core_app.get("/")
        async def serve_index() -> FileResponse:
            return FileResponse(resolved_dist / "index.html")

    return core_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="product-hub-server")
    parser.add_argument("--host", default=os.environ.get("PRODUCT_HUB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PRODUCT_HUB_PORT", "8765")))
    parser.add_argument("--data-dir", default=os.environ.get("PRODUCT_HUB_DATA_DIR", str(APP_ROOT / "data")))
    parser.add_argument("--dist-dir", default=os.environ.get("PRODUCT_HUB_DIST_DIR", str(APP_ROOT / "dist-web")))
    args = parser.parse_args()

    app = create_desktop_app(
        data_dir=args.data_dir,
        dist_dir=args.dist_dir,
        listen_port=args.port,
        listen_host=args.host,
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        timeout_graceful_shutdown=3,
        proxy_headers=False,
        forwarded_allow_ips="",
    )


if __name__ == "__main__":
    main()
