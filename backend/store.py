"""Local SQLite store (WAL mode) for GeeFox Desktop rules, task runs, and runtime profiles."""

from __future__ import annotations

import json
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Literal
from urllib.parse import urlsplit
import uuid

from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.models.ir import GFlowWorkflow
from backend.code_flow_schema import (
    detect_shared_module_references,
    is_code_flow_workflow,
    is_managed_browser_code_flow,
    normalize_code_flow_workflow,
    validate_no_secret_input_defaults,
    validate_python_syntax,
    validate_secret_profile_name,
    validate_shared_module_name,
)
from backend.code_flow_security import (
    SecretBox,
    is_masked_placeholder,
    is_sensitive_key,
    mask_secret_value,
    redact_inputs,
)
from backend.public_sanitizer import sanitize_output_target_summary
from backend.db_adapter import (
    DEFAULT_STORAGE_CONFIG,
    DBConnection,
    DatabaseAdapter,
    describe_storage_engine,
    load_storage_config,
    mask_storage_config,
    save_storage_config,
)
from backend.extension_bridge import normalize_extension_config
from backend.runtime_providers import (
    DesktopBrowserPool, browser_executable_file, create_provider_from_profile, discover_local_browsers,
    probe_browser_profile, runtime_connection_mode,
)
from geefox_actuator.browser.fingerprint import (
    normalize_fingerprint_config, read_profile_seed,
)


RUNTIME_NAMES = {
    "rt_local_edge": "本地Edge环境",
    "rt_local_chrome": "本地Chrome环境",
    "rt_cloakbrowser": "本地CloakBrowser环境",
    "rt_extension_bridge": "Product Hub 插件连接",
}
RUNTIME_TAGS = {
    "rt_local_edge": "默认推荐",
    "rt_local_chrome": "默认推荐",
    "rt_cloakbrowser": "指纹浏览器",
    "rt_extension_bridge": "真实浏览器",
}
RUNTIME_DESCRIPTIONS = {
    "local-chrome": "使用本机安装的 Chrome，支持本地启动和本地 CDP 连接。",
    "local-edge": "使用本机安装的 Edge，支持本地启动和本地 CDP 连接。",
    "cloakbrowser": "CloakBrowser 是一款开源的指纹浏览器，可以随机/自定义指纹，适用于反爬对抗。",
    "extension-bridge": "通过「Product Hub」扩展直接接管您日常使用的 Chrome/Edge 浏览器，保留真实登录态、Cookie 与扩展插件，零冲突执行自动化流程。",
}
LOCAL_RUNTIME_FEATURES = ("本地启动", "CDP连接")
RUNTIME_FEATURES = {
    "local-chrome": LOCAL_RUNTIME_FEATURES,
    "local-edge": LOCAL_RUNTIME_FEATURES,
    "cloakbrowser": (*LOCAL_RUNTIME_FEATURES, "随机指纹"),
    "extension-bridge": ("一键配对", "真实登录态", "零端口冲突"),
}
TAB_ISOLATION = "任务和调试会话各用独立浏览器上下文。新会话可读取同一资料目录已保存的登录状态。"
DEFAULT_TASK_PARALLELISM = 3
MAX_TASK_PARALLELISM = 16
DEFAULT_CAPTURE_STEP_SCREENSHOTS = True
VALID_RECURRING_MISFIRE_POLICIES = ("skip", "run_once_if_within", "ask")
VALID_MISFIRE_GRACE_MINUTES = (0, 15, 30, 120, 1440)
VALID_STARTUP_CATCHUP_DELAYS = (0, 10, 15, 30, 60)
DEFAULT_SCHEDULER_SETTINGS: dict[str, Any] = {
    "recurringMisfirePolicy": "skip",
    "misfireGraceMinutes": 30,
    "detectSleepWakeMisfire": False,
    "startupCatchupDelaySec": 0,
}
VALID_OUTPUT_TARGET_KINDS = ("kafka", "rabbitmq", "redis_stream", "webhook")
OUTPUT_TARGET_SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "kafka": ("saslPassword",),
    "rabbitmq": ("password",),
    "redis_stream": ("password",),
    "webhook": ("authToken",),
}
VALID_PROXY_SOURCE_TYPES = ("static", "dynamic_pool")
VALID_DYNAMIC_PROXY_PROVIDERS = ("kdl_dps", "generic_http_api")
VALID_PROXY_ROTATION_POLICIES = ("sticky_session", "per_task", "per_request")
DEFAULT_KDL_BASE_URL = "https://dps.kdlapi.com"
DYNAMIC_PROXY_PROVIDER_LABELS: dict[str, str] = {
    "kdl_dps": "快代理私密代理 (KDL DPS)",
    "generic_http_api": "通用 HTTP 提取 API",
}


def normalize_proxy_source_type(raw: Any) -> str:
    val = str(raw or "static").strip().lower()
    if val not in VALID_PROXY_SOURCE_TYPES:
        raise ValueError(f"不支持的代理来源类型：{raw!r}（仅支持 static / dynamic_pool）。")
    return val


def normalize_dynamic_pool_config(
    provider_kind: str,
    raw_config: dict[str, Any] | None,
    *,
    protocol: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Validate and normalize dynamic proxy pool config. Returns `(effective_protocol, config)`."""
    from geefox_actuator.browser.proxy import normalize_proxy_protocol, parse_proxy_url

    provider = str(provider_kind or "").strip().lower()
    if provider not in VALID_DYNAMIC_PROXY_PROVIDERS:
        raise ValueError("动态代理池必须指定有效的提供商（kdl_dps 或 generic_http_api）。")

    cfg = dict(raw_config or {}) if isinstance(raw_config, dict) else {}

    def _int_in_range(field_name: str, default: int, lo: int, hi: int, label: str) -> int:
        raw_val = cfg.get(field_name)
        if raw_val is None or raw_val == "":
            return default
        try:
            num = int(raw_val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}必须为整数。") from exc
        if num < lo or num > hi:
            raise ValueError(f"{label}必须在 {lo}–{hi} 之间。")
        return num

    pool_size = _int_in_range("poolSize", 5, 1, 50, "代理池容量")
    ttl_seconds = _int_in_range("ttlSeconds", 1680, 60, 86400, "IP 有效期（秒）")
    refresh_buffer = _int_in_range("refreshBufferSeconds", 30, 0, 600, "提前刷新缓冲（秒）")
    if refresh_buffer >= ttl_seconds:
        raise ValueError("提前刷新缓冲时间必须小于 IP 有效期。")
    quota_warn = _int_in_range("quotaWarnThreshold", 100, 0, 10_000_000, "低额度预警阈值")

    rotation_policy = str(cfg.get("rotationPolicy") or "sticky_session").strip().lower()
    if rotation_policy not in VALID_PROXY_ROTATION_POLICIES:
        raise ValueError(
            f"不支持的轮换策略：{rotation_policy!r}（仅支持 sticky_session / per_task / per_request）。"
        )

    raw_relay = str(cfg.get("relayProxyUrl") or "").strip()
    relay_proxy_url = ""
    if raw_relay:
        parsed_relay = parse_proxy_url(raw_relay, default_protocol="socks5")
        relay_proxy_url = parsed_relay.as_url() if parsed_relay.protocol != "socks4" else raw_relay

    explicit_proto = normalize_proxy_protocol(protocol) if (protocol is not None and str(protocol).strip()) else None

    if provider == "kdl_dps":
        base_url = str(cfg.get("baseUrl") or DEFAULT_KDL_BASE_URL).strip().rstrip("/")
        if not base_url:
            base_url = DEFAULT_KDL_BASE_URL
        parsed_base = urlsplit(base_url)
        if parsed_base.scheme.lower() not in ("http", "https") or not parsed_base.netloc:
            raise ValueError("KDL API 地址必须为有效的 http:// 或 https:// URL。")

        raw_pt = cfg.get("kdlPt")
        if raw_pt is not None and raw_pt != "":
            try:
                kdl_pt = int(raw_pt)
            except (TypeError, ValueError) as exc:
                raise ValueError("KDL 协议类型 kdlPt 必须为 1（HTTP）或 2（SOCKS5）。") from exc
            if kdl_pt not in (1, 2):
                raise ValueError("KDL 协议类型 kdlPt 仅支持 1（HTTP）或 2（SOCKS5）。")
        elif explicit_proto in ("http", "https"):
            kdl_pt = 1
        else:
            kdl_pt = 2

        if kdl_pt == 2:
            eff_proto = "socks5h" if explicit_proto == "socks5h" else "socks5"
        else:
            eff_proto = "https" if explicit_proto == "https" else "http"

        out_kdl: dict[str, Any] = {
            "baseUrl": base_url,
            "poolSize": pool_size,
            "ttlSeconds": ttl_seconds,
            "refreshBufferSeconds": refresh_buffer,
            "rotationPolicy": rotation_policy,
            "quotaWarnThreshold": quota_warn,
            "kdlPt": kdl_pt,
        }
        if relay_proxy_url:
            out_kdl["relayProxyUrl"] = relay_proxy_url
        return eff_proto, out_kdl

    # generic_http_api
    fetch_url = str(cfg.get("fetchUrl") or "").strip()
    if not fetch_url:
        raise ValueError("通用 HTTP 提取 API 必须填写提取 URL（fetchUrl）。")
    parsed_fetch = urlsplit(fetch_url)
    if parsed_fetch.scheme.lower() not in ("http", "https") or not parsed_fetch.netloc:
        raise ValueError("提取 URL 必须为有效的 http:// 或 https:// 地址。")

    method = str(cfg.get("method") or "GET").strip().upper()
    if method not in ("GET", "POST"):
        raise ValueError("通用 HTTP 提取 API 仅支持 GET 或 POST 请求方法。")

    raw_headers = cfg.get("headers")
    clean_headers: dict[str, str] = {}
    if raw_headers is not None:
        if not isinstance(raw_headers, dict):
            raise ValueError("自定义请求头 headers 必须为键值对对象。")
        for hk, hv in raw_headers.items():
            k = str(hk or "").strip()
            if not k:
                continue
            clean_headers[k] = str(hv or "").strip()

    list_json_path = str(cfg.get("listJsonPath") or "").strip()
    quota_json_path = str(cfg.get("quotaJsonPath") or "").strip()
    raw_fmt = str(cfg.get("responseFormat") or "").strip().lower()
    if not raw_fmt:
        response_format = "json" if list_json_path else "text_lines"
    elif raw_fmt in ("json", "text_lines"):
        response_format = raw_fmt
    else:
        raise ValueError("响应格式仅支持 json 或 text_lines。")

    raw_default_proto = str(cfg.get("defaultProtocol") or "").strip()
    if raw_default_proto:
        default_proto = normalize_proxy_protocol(raw_default_proto)
    elif explicit_proto:
        default_proto = explicit_proto
    else:
        default_proto = "http"

    eff_proto = explicit_proto or default_proto

    out_gen: dict[str, Any] = {
        "fetchUrl": fetch_url,
        "method": method,
        "headers": clean_headers,
        "responseFormat": response_format,
        "listJsonPath": list_json_path,
        "quotaJsonPath": quota_json_path,
        "defaultProtocol": default_proto,
        "poolSize": pool_size,
        "ttlSeconds": ttl_seconds,
        "refreshBufferSeconds": refresh_buffer,
        "rotationPolicy": rotation_policy,
        "quotaWarnThreshold": quota_warn,
    }
    if relay_proxy_url:
        out_gen["relayProxyUrl"] = relay_proxy_url
    return eff_proto, out_gen
MIGRATION_TABLES: tuple[str, ...] = (
    "schema_meta",
    "runtime_profiles",
    "rules",
    "rule_snapshots",
    "task_runs",
    "desktop_settings",
    "desktop_preferences",
    "agent_conversations",
    "scheduled_jobs",
    "missed_schedule_alerts",
    "output_target_profiles",
    "emitted_records",
    "proxy_profiles",
    "secret_profiles",
    "shared_modules",
)
DEFAULT_RUNTIME_PRIORITY = (
    ("rt_cloakbrowser", "cloakbrowser"),
    ("rt_local_chrome", "local-chrome"),
    ("rt_local_edge", "local-edge"),
)


class RuleVersionConflictError(Exception):
    """Raised when an optimistic concurrency check fails on workflow save."""

    def __init__(self, rule_id: str, current_version: int, expected_version: int) -> None:
        self.rule_id = rule_id
        self.current_version = current_version
        self.expected_version = expected_version
        super().__init__(
            f"流程 '{rule_id}' 版本冲突：期望版本 {expected_version}，当前存储版本 {current_version}。"
        )


class SharedModuleInUseError(Exception):
    """Raised when deleting a shared module that is still referenced by saved workflows."""

    def __init__(self, name: str, referenced_by: list[dict[str, str]]) -> None:
        self.name = name
        self.referenced_by = list(referenced_by)
        refs_text = "、".join(
            f"{item.get('ruleName') or item.get('ruleId')} ({item.get('ruleId')})"
            for item in self.referenced_by[:5]
        )
        if len(self.referenced_by) > 5:
            refs_text += f" 等 {len(self.referenced_by)} 个流程"
        super().__init__(
            f"共享模块 '{name}' 仍被流程引用，无法直接删除：{refs_text}（可先移除引用或传 force=true 强制删除）。"
        )


class SecretProfileConflictError(Exception):
    """Raised when creating or renaming a secret profile collides with an existing profile name."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"凭据配置名 '{name}' 已存在，请更换名称或选择已有凭据进行编辑。")


def select_default_runtime_id(installations: dict[str, dict[str, Any]]) -> str:
    """Choose the default runtime for fresh installs in priority: CloakBrowser > Chrome > Edge."""
    for runtime_id, kind in DEFAULT_RUNTIME_PRIORITY:
        if installations.get(kind, {}).get("installed"):
            return runtime_id
    return "rt_local_edge"


def extract_target_domain(workflow: dict[str, Any]) -> str:
    if is_code_flow_workflow(workflow):
        return "code.flow"
    for node_type in ("page.navigate", "net.http_request"):
        for node in workflow.get("nodes", []):
            if node.get("type") == node_type:
                url_cfg = node.get("config", {}).get("url")
                raw = url_cfg.get("value") if isinstance(url_cfg, dict) else url_cfg
                if isinstance(raw, str) and raw.strip():
                    url = raw.strip()
                    if not url.startswith(("http://", "https://", "file://")):
                        url = "https://" + url
                    try:
                        host = urlsplit(url).hostname
                    except ValueError:
                        continue  # A draft may contain an address that is still being edited.
                    if host:
                        return host
    return "local.workflow"


def read_workflow(raw: str) -> dict[str, Any]:
    workflow = json.loads(raw)
    if is_code_flow_workflow(workflow):
        return normalize_code_flow_workflow(workflow, validate_syntax=False)
    if any(key not in workflow for key in ("version", "inputs", "nodes", "edges", "stateSchema")) or any(
        "position" not in node or "config" not in node for node in workflow["nodes"]
    ):
        # Earlier Desktop API saves accepted omitted Core defaults. Fill them when exposing old files to the UI.
        return GFlowWorkflow.model_validate(workflow).model_dump(mode="json")
    return workflow


def _legacy_seed_workflows() -> list[tuple[str, str, dict[str, Any]]]:
    hn_wf = {
        "version": "1.0",
        "id": "rule_hn_hot",
        "name": "Hacker News 首页热榜与评论深度采集",
        "description": "使用本地 Chrome 采集 Hacker News 热门技术文章标题、链接与评分。",
        "inputs": [],
        "stateSchema": [],
        "nodes": [
            {
                "id": "n_start",
                "slug": "start",
                "type": "flow.start",
                "label": "流程入口与环境",
                "position": {"x": 60, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {"viewportWidth": 1440, "viewportHeight": 900, "locale": "zh-CN", "timezoneId": "Asia/Shanghai"},
                "policy": {"timeoutMs": 30000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "n_nav",
                "slug": "open_hn",
                "type": "page.navigate",
                "label": "打开 HN 热榜首页",
                "position": {"x": 340, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {"action": "goto", "url": "https://news.ycombinator.com", "waitUntil": "domcontentloaded"},
                "policy": {"timeoutMs": 30000, "retryCount": 1, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "n_wait",
                "slug": "wait_rows",
                "type": "wait.until",
                "label": "等待文章列表挂载",
                "position": {"x": 620, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {"mode": "selector", "state": "visible", "locator": {"primary": {"strategy": "css", "value": "tr.athing"}, "fallbacks": []}},
                "policy": {"timeoutMs": 15000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "n_ext",
                "slug": "extract_news",
                "type": "extract.structured",
                "label": "提取热榜文章列表",
                "position": {"x": 900, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {
                    "mode": "list",
                    "itemLocator": {"primary": {"strategy": "css", "value": "tr.athing"}, "fallbacks": []},
                    "fields": [
                        {"name": "title", "selector": ".titleline > a", "extract": "innerText", "type": "string"},
                        {"name": "url", "selector": ".titleline > a", "extract": "href", "type": "url"},
                        {"name": "rank", "selector": ".rank", "extract": "innerText", "type": "string"},
                    ],
                },
                "policy": {"timeoutMs": 20000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "n_emit",
                "slug": "emit_news",
                "type": "output.emit",
                "label": "标准结果输出",
                "position": {"x": 1180, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {
                    "datasetName": "hn_articles",
                    "items": {"$kind": "ref", "source": "node", "slug": "extract_news", "path": "items"},
                    "dedupeKey": "url",
                    "exportFile": False,
                },
                "policy": {"timeoutMs": 15000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
        ],
        "edges": [
            {"id": "e1", "source": "n_start", "target": "n_nav", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "e2", "source": "n_nav", "target": "n_wait", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "e3", "source": "n_wait", "target": "n_ext", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "e4", "source": "n_ext", "target": "n_emit", "sourceHandle": "out", "targetHandle": "in"},
        ],
    }

    books_wf = {
        "version": "1.0",
        "id": "rule_books_paginated",
        "name": "Books to Scrape 图书目录自动翻页采集",
        "description": "演示分页循环容器与多字段图书卡片结构化提取。",
        "inputs": [],
        "stateSchema": [],
        "nodes": [
            {
                "id": "b_start",
                "slug": "start",
                "type": "flow.start",
                "label": "流程入口与环境",
                "position": {"x": 50, "y": 150},
                "parentId": None,
                "disabled": False,
                "config": {"viewportWidth": 1440, "viewportHeight": 900},
                "policy": {"timeoutMs": 30000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "b_nav",
                "slug": "open_catalog",
                "type": "page.navigate",
                "label": "打开图书目录首页",
                "position": {"x": 320, "y": 150},
                "parentId": None,
                "disabled": False,
                "config": {"action": "goto", "url": "https://books.toscrape.com", "waitUntil": "domcontentloaded"},
                "policy": {"timeoutMs": 30000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "b_loop",
                "slug": "page_loop",
                "type": "control.loop",
                "label": "自动翻页循环容器 (2页)",
                "position": {"x": 590, "y": 60},
                "width": 560,
                "height": 240,
                "parentId": None,
                "disabled": False,
                "config": {"mode": "count", "maxIterations": 2},
                "policy": {"timeoutMs": 60000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "b_ext",
                "slug": "extract_books",
                "type": "extract.structured",
                "label": "提取当页图书卡片",
                "position": {"x": 28, "y": 82},
                "parentId": "b_loop",
                "disabled": False,
                "config": {
                    "mode": "list",
                    "itemLocator": {"primary": {"strategy": "css", "value": "article.product_pod"}, "fallbacks": []},
                    "fields": [
                        {"name": "title", "selector": "h3 a", "extract": "attribute", "attribute": "title", "type": "string"},
                        {"name": "price", "selector": ".price_color", "extract": "innerText", "type": "string"},
                        {"name": "link", "selector": "h3 a", "extract": "href", "type": "url"},
                    ],
                },
                "policy": {"timeoutMs": 20000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "b_emit",
                "slug": "emit_books",
                "type": "output.emit",
                "label": "写入图书数据集",
                "position": {"x": 290, "y": 82},
                "parentId": "b_loop",
                "disabled": False,
                "config": {
                    "datasetName": "books_catalog",
                    "items": {"$kind": "ref", "source": "node", "slug": "extract_books", "path": "items"},
                    "dedupeKey": "link",
                    "exportFile": False,
                },
                "policy": {"timeoutMs": 15000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
        ],
        "edges": [
            {"id": "be1", "source": "b_start", "target": "b_nav", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "be2", "source": "b_nav", "target": "b_loop", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "be3", "source": "b_ext", "target": "b_emit", "sourceHandle": "out", "targetHandle": "in"},
        ],
    }

    quotes_wf = {
        "version": "1.0",
        "id": "rule_quotes_cloak",
        "name": "高风控站点动态名言与标签反检测采集",
        "description": "绑定开源 CloakBrowser 反检测内核，提取动态渲染的名言、作者与标签。",
        "inputs": [],
        "stateSchema": [],
        "nodes": [
            {
                "id": "q_start",
                "slug": "start",
                "type": "flow.start",
                "label": "流程入口 (CloakBrowser)",
                "position": {"x": 60, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {"viewportWidth": 1440, "viewportHeight": 900},
                "policy": {"timeoutMs": 30000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "q_nav",
                "slug": "open_quotes",
                "type": "page.navigate",
                "label": "打开动态渲染页",
                "position": {"x": 340, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {"action": "goto", "url": "https://quotes.toscrape.com/js/", "waitUntil": "domcontentloaded"},
                "policy": {"timeoutMs": 30000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "q_ext",
                "slug": "extract_quotes",
                "type": "extract.structured",
                "label": "提取名言与作者",
                "position": {"x": 620, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {
                    "mode": "list",
                    "itemLocator": {"primary": {"strategy": "css", "value": "div.quote"}, "fallbacks": []},
                    "fields": [
                        {"name": "quote", "selector": "span.text", "extract": "innerText", "type": "string"},
                        {"name": "author", "selector": "small.author", "extract": "innerText", "type": "string"},
                    ],
                },
                "policy": {"timeoutMs": 20000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
            {
                "id": "q_emit",
                "slug": "emit_quotes",
                "type": "output.emit",
                "label": "标准结果输出",
                "position": {"x": 900, "y": 140},
                "parentId": None,
                "disabled": False,
                "config": {
                    "datasetName": "quotes_dataset",
                    "items": {"$kind": "ref", "source": "node", "slug": "extract_quotes", "path": "items"},
                    "dedupeKey": "quote",
                    "exportFile": False,
                },
                "policy": {"timeoutMs": 15000, "retryCount": 0, "retryBackoffMs": 1000, "jitterDelayMs": [0, 0], "onError": "fail"},
            },
        ],
        "edges": [
            {"id": "qe1", "source": "q_start", "target": "q_nav", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "qe2", "source": "q_nav", "target": "q_ext", "sourceHandle": "out", "targetHandle": "in"},
            {"id": "qe3", "source": "q_ext", "target": "q_emit", "sourceHandle": "out", "targetHandle": "in"},
        ],
    }

    return [
        ("rule_hn_hot", "rt_local_chrome", hn_wf),
        ("rule_books_paginated", "rt_local_edge", books_wf),
        ("rule_quotes_cloak", "rt_cloakbrowser", quotes_wf),
    ]


def _upgrade_sample(workflow: dict[str, Any]) -> dict[str, Any]:
    workflow = deepcopy(workflow)
    if workflow["id"] == "rule_quotes_cloak":
        workflow.update(name="动态名言与标签采集", description="提取动态渲染页面中的名言、作者和标签。")
    for node in workflow["nodes"]:
        config = node["config"]
        if node["type"] == "wait.until":
            node["config"] = {"waitMode": "selectorState", "elementState": config["state"],
                              "locator": {"selector": config["locator"]["primary"]["value"]}}
        elif node["type"] == "control.loop":
            node["config"] = {"loopMode": "pagination", "maxIterations": 2,
                              "nextPageLocator": {"selector": "li.next > a"}}
        elif node["type"] == "extract.structured":
            config["containerLocator"] = {"selector": config.pop("itemLocator")["primary"]["value"]}
            for field in config["fields"]:
                source = field.pop("extract")
                field["source"] = "resolvedUrl" if source == "href" else source
        elif node["type"] == "output.emit":
            binding = config["items"]
            node["config"] = {"datasetName": config["datasetName"],
                              "source": {"$kind": "ref", "path": f"{binding['slug']}.{binding['path']}"},
                              "exportFormat": "none"}
    return workflow


def _seed_workflows() -> list[tuple[str, str, dict[str, Any]]]:
    return [(rule_id, runtime, _upgrade_sample(workflow)) for rule_id, runtime, workflow in _legacy_seed_workflows()]


class DesktopStore:
    def __init__(self, data_dir: str | Path, *, report_boot_stage: Callable[[str], None] | None = None) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "desktop.db"
        self._lock = threading.RLock()
        self._emitted_summary_cache: tuple[float, str, dict[str, Any]] | None = None
        self._emitted_summary_ttl_sec: float = 5.0
        self._secret_box = SecretBox(self.data_dir)
        self._change_cb: Callable[[str, str, str | None, dict[str, Any] | None], None] | None = None
        self._browser_installations: dict[str, dict[str, Any]] = {}
        self.storage_warning: str | None = None
        if report_boot_stage is not None:
            report_boot_stage("browsers")
        self.refresh_browser_installations()
        configured = load_storage_config(self.data_dir)
        self._configured_storage = dict(configured)
        self._db = DatabaseAdapter(self.data_dir, configured)
        try:
            self._init_db()
        except Exception as exc:
            if self._db.engine == "sqlite":
                raise
            # Fail closed when an external DB (MySQL/PostgreSQL) is explicitly configured:
            # NEVER silently fall back to local SQLite and cause split-brain writes.
            raise RuntimeError(
                f"无法连接或初始化已配置的外部存储 {describe_storage_engine(configured)}：{exc}。"
                "已拒绝回退至本地 SQLite 以避免脑裂写入，请检查数据库服务状态或存储配置。"
            ) from exc
        self.materialize_shared_modules()

    def set_change_callback(
        self,
        cb: Callable[[str, str, str | None, dict[str, Any] | None], None] | None,
    ) -> None:
        self._change_cb = cb

    def _notify_change(
        self,
        topic: str,
        action: str = "changed",
        entity_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        cb = self._change_cb
        if cb is not None:
            try:
                cb(topic, action, entity_id, meta)
            except Exception:
                pass

    @property
    def engine(self) -> str:
        return self._db.engine

    @property
    def storage_config(self) -> dict[str, Any]:
        return dict(self._db.config)

    def active_storage_summary(self) -> str:
        """Lightweight in-memory storage summary (zero SQL queries; safe on hot paths)."""
        return describe_storage_engine(self._db.config)

    def refresh_browser_installations(self) -> None:
        self._browser_installations = discover_local_browsers()

    def _connect(self) -> DBConnection:
        return self._db.connect()

    def _ensure_schema_on(self, adapter: DatabaseAdapter, *, seed_if_empty: bool = True) -> None:
        t = adapter.t
        pk = adapter.pk_str
        s_str = adapter.short_str
        l_txt = adapter.long_text
        flt = adapter.float_type
        big = adapter.bigint_type

        with closing(adapter.connect()) as conn:
            with conn:
                adapter.ensure_sqlite_wal(conn)
                adapter.prepare_ddl_session(conn, lock_wait_timeout_sec=15)
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("schema_meta")} (
                        meta_key {pk} PRIMARY KEY,
                        meta_value {s_str} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("runtime_profiles")} (
                        id {pk} PRIMARY KEY,
                        name {s_str} NOT NULL,
                        kind {pk} NOT NULL,
                        logo_key {pk} NOT NULL,
                        tag {s_str} NOT NULL,
                        is_default INTEGER NOT NULL DEFAULT 0,
                        summary {l_txt} NOT NULL,
                        features_json {l_txt} NOT NULL,
                        executable_path {l_txt} NOT NULL,
                        connection_mode {pk} NOT NULL DEFAULT 'launch',
                        cdp_endpoint {l_txt} NOT NULL,
                        user_data_dir {l_txt} NOT NULL,
                        tab_isolation {l_txt} NOT NULL,
                        headless INTEGER NOT NULL DEFAULT 1,
                        proxy_url {s_str} NOT NULL DEFAULT '',
                        fingerprint_config_json {l_txt},
                        last_probe_json {l_txt} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("rules")} (
                        id {pk} PRIMARY KEY,
                        name {s_str} NOT NULL,
                        description {l_txt} NOT NULL,
                        target_domain {s_str} NOT NULL,
                        runtime_id {pk} NOT NULL,
                        node_count INTEGER NOT NULL,
                        last_run_id {pk},
                        last_run_status {pk} NOT NULL DEFAULT 'idle',
                        last_run_rows INTEGER NOT NULL DEFAULT 0,
                        last_run_at {pk},
                        workflow_json {l_txt} NOT NULL,
                        flow_kind {pk} NOT NULL DEFAULT 'graph',
                        version INTEGER NOT NULL DEFAULT 1,
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("rule_snapshots")} (
                        id {pk} PRIMARY KEY,
                        rule_id {pk} NOT NULL,
                        version INTEGER NOT NULL,
                        flow_kind {pk} NOT NULL DEFAULT 'code',
                        name {s_str} NOT NULL,
                        description {l_txt} NOT NULL,
                        workflow_json {l_txt} NOT NULL,
                        note {s_str} NOT NULL DEFAULT '',
                        created_at {pk} NOT NULL
                    )
                    """
                )
                flow_kind_col = "TEXT" if adapter.engine == "sqlite" else "VARCHAR(32)"
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("task_runs")} (
                        run_id {pk} PRIMARY KEY,
                        rule_id {pk} NOT NULL,
                        rule_name {s_str} NOT NULL,
                        flow_kind {flow_kind_col} NOT NULL DEFAULT 'graph',
                        runtime_id {pk} NOT NULL,
                        runtime_name {s_str} NOT NULL,
                        status {pk} NOT NULL,
                        progress_text {s_str} NOT NULL,
                        total_steps INTEGER NOT NULL DEFAULT 0,
                        completed_steps INTEGER NOT NULL DEFAULT 0,
                        total_rows INTEGER NOT NULL DEFAULT 0,
                        duration_ms {flt} NOT NULL DEFAULT 0,
                        error_message {l_txt},
                        workflow_snapshot_json {l_txt} NOT NULL,
                        traces_json {l_txt} NOT NULL,
                        datasets_json {l_txt} NOT NULL,
                        diagnostics_json {l_txt},
                        started_at {pk} NOT NULL,
                        finished_at {pk},
                        execution_started_at {pk},
                        request_json {l_txt},
                        trigger_source {pk} NOT NULL DEFAULT 'manual',
                        schedule_id {pk},
                        schedule_name {s_str},
                        queue_seq {big} NOT NULL DEFAULT 0
                    )
                    """
                )
                if adapter.engine == "sqlite":
                    conn.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {t("desktop_settings")} (
                            key TEXT PRIMARY KEY,
                            value INTEGER NOT NULL
                        )
                        """
                    )
                else:
                    conn.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {t("desktop_settings")} (
                            { "`key`" if adapter.engine == "mysql" else '"key"' } {pk} PRIMARY KEY,
                            value INTEGER NOT NULL
                        )
                        """
                    )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("agent_conversations")} (
                        id {pk} NOT NULL,
                        rule_id {pk} NOT NULL,
                        title {s_str} NOT NULL,
                        messages_json {l_txt} NOT NULL,
                        message_count INTEGER NOT NULL DEFAULT 0,
                        last_status {pk} NOT NULL DEFAULT 'idle',
                        preview {l_txt} NOT NULL,
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL,
                        PRIMARY KEY (rule_id, id)
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("scheduled_jobs")} (
                        id {pk} PRIMARY KEY,
                        name {s_str} NOT NULL,
                        rule_id {pk} NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        status {pk} NOT NULL DEFAULT 'active',
                        mode {pk} NOT NULL,
                        config_json {l_txt} NOT NULL,
                        summary_text {s_str} NOT NULL DEFAULT '',
                        timezone {pk} NOT NULL DEFAULT 'local',
                        runtime_id {pk},
                        inputs_json {l_txt} NOT NULL,
                        headless INTEGER,
                        overlap_policy {pk} NOT NULL DEFAULT 'skip',
                        misfire_policy {pk} NOT NULL DEFAULT 'skip',
                        misfire_grace_sec INTEGER NOT NULL DEFAULT 1800,
                        next_run_at {pk},
                        last_triggered_at {pk},
                        last_trigger_status {pk},
                        last_run_id {pk},
                        last_error {l_txt},
                        run_count INTEGER NOT NULL DEFAULT 0,
                        skip_count INTEGER NOT NULL DEFAULT 0,
                        created_by {pk} NOT NULL DEFAULT 'user',
                        idempotency_key {pk},
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("desktop_preferences")} (
                        { "`key`" if adapter.engine == "mysql" else ('"key"' if adapter.engine == "postgresql" else "key") } {pk} PRIMARY KEY,
                        value_json {l_txt} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("missed_schedule_alerts")} (
                        schedule_id {pk} PRIMARY KEY,
                        schedule_name {s_str} NOT NULL,
                        rule_id {pk} NOT NULL,
                        rule_name {s_str} NOT NULL,
                        mode {pk} NOT NULL,
                        scheduled_at {pk} NOT NULL,
                        missed_count INTEGER NOT NULL DEFAULT 1,
                        reason {pk} NOT NULL DEFAULT 'startup',
                        detected_at {pk} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("output_target_profiles")} (
                        id {pk} PRIMARY KEY,
                        name {s_str} NOT NULL,
                        kind {pk} NOT NULL,
                        config_json {l_txt} NOT NULL,
                        is_default INTEGER NOT NULL DEFAULT 0,
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("emitted_records")} (
                        id {pk} PRIMARY KEY,
                        run_id {pk} NOT NULL,
                        rule_id {pk} NOT NULL,
                        rule_name {s_str} NOT NULL,
                        schedule_id {pk},
                        trigger_source {pk} NOT NULL DEFAULT 'manual',
                        node_id {pk} NOT NULL,
                        dataset_name {pk} NOT NULL,
                        record_index INTEGER NOT NULL DEFAULT 0,
                        payload_json {l_txt} NOT NULL,
                        preview_text {s_str} NOT NULL DEFAULT '',
                        deliveries_json {l_txt} NOT NULL,
                        has_delivery_error INTEGER NOT NULL DEFAULT 0,
                        emitted_at {pk} NOT NULL,
                        cache_refs_json {l_txt},
                        business_key {pk},
                        dedup_scope_key {pk}
                    )
                    """
                )

                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("secret_profiles")} (
                        id {pk} PRIMARY KEY,
                        name {pk} NOT NULL UNIQUE,
                        description {l_txt} NOT NULL,
                        encrypted_fields_json {l_txt} NOT NULL,
                        field_names_json {l_txt} NOT NULL,
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )

                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("shared_modules")} (
                        name {pk} PRIMARY KEY,
                        description {l_txt} NOT NULL,
                        code {l_txt} NOT NULL,
                        version INTEGER NOT NULL DEFAULT 1,
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )

                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t("proxy_profiles")} (
                        id {pk} PRIMARY KEY,
                        name {s_str} NOT NULL,
                        protocol {pk} NOT NULL,
                        host {s_str} NOT NULL,
                        port INTEGER NOT NULL,
                        username {s_str} NOT NULL DEFAULT '',
                        password {s_str} NOT NULL DEFAULT '',
                        bypass {l_txt} NOT NULL,
                        group_name {s_str} NOT NULL DEFAULT '',
                        enabled INTEGER NOT NULL DEFAULT 1,
                        is_default INTEGER NOT NULL DEFAULT 0,
                        last_test_json {l_txt} NOT NULL,
                        source_type {pk} NOT NULL DEFAULT 'static',
                        provider_kind {pk} NOT NULL DEFAULT '',
                        pool_config_json {l_txt},
                        encrypted_provider_secrets_json {l_txt},
                        created_at {pk} NOT NULL,
                        updated_at {pk} NOT NULL
                    )
                    """
                )

                # Legacy column migrations (existing SQLite desktop.db upgrades)
                rt_columns = adapter.table_columns(conn, "runtime_profiles")
                if "connection_mode" not in rt_columns:
                    self._migrate_runtime_modes(conn, adapter)
                if "fingerprint_config_json" not in rt_columns:
                    conn.execute(f"ALTER TABLE {t('runtime_profiles')} ADD COLUMN fingerprint_config_json {l_txt}")
                    conn.execute(f"UPDATE {t('runtime_profiles')} SET fingerprint_config_json = '{{}}' WHERE fingerprint_config_json IS NULL")

                task_columns = adapter.table_columns(conn, "task_runs")
                if "execution_started_at" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN execution_started_at {pk}")
                    conn.execute(f"UPDATE {t('task_runs')} SET execution_started_at = started_at WHERE status != 'queued'")
                if "request_json" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN request_json {l_txt}")
                if "trigger_source" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN trigger_source {pk} NOT NULL DEFAULT 'manual'")
                if "schedule_id" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN schedule_id {pk}")
                if "schedule_name" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN schedule_name {s_str}")
                if "queue_seq" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN queue_seq {big} NOT NULL DEFAULT 0")
                    if adapter.engine == "sqlite":
                        conn.execute(f"UPDATE {t('task_runs')} SET queue_seq = rowid WHERE queue_seq = 0")
                if "proxy_mode" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN proxy_mode {pk} NOT NULL DEFAULT 'inherit'")
                if "proxy_id" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN proxy_id {pk}")
                if "proxy_name" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN proxy_name {s_str}")
                if "diagnostics_json" not in task_columns:
                    conn.execute(f"ALTER TABLE {t('task_runs')} ADD COLUMN diagnostics_json {l_txt}")
                if "flow_kind" not in task_columns:
                    conn.execute(
                        f"ALTER TABLE {t('task_runs')} ADD COLUMN flow_kind {flow_kind_col} NOT NULL DEFAULT 'graph'"
                    )
                    existing_task_rows = conn.execute(
                        f"SELECT run_id, workflow_snapshot_json FROM {t('task_runs')}"
                    ).fetchall()
                    code_run_ids: list[tuple[str]] = []
                    for tr in existing_task_rows:
                        try:
                            snap_obj = json.loads(tr["workflow_snapshot_json"] or "{}")
                        except Exception:
                            snap_obj = {}
                        if is_code_flow_workflow(snap_obj):
                            code_run_ids.append((str(tr["run_id"]),))
                    if code_run_ids:
                        conn.executemany(
                            f"UPDATE {t('task_runs')} SET flow_kind = 'code' WHERE run_id = ?",
                            code_run_ids,
                        )

                rule_columns = adapter.table_columns(conn, "rules")
                if "version" not in rule_columns:
                    conn.execute(f"ALTER TABLE {t('rules')} ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
                if "flow_kind" not in rule_columns:
                    conn.execute(f"ALTER TABLE {t('rules')} ADD COLUMN flow_kind {pk} NOT NULL DEFAULT 'graph'")

                sch_columns = adapter.table_columns(conn, "scheduled_jobs")
                if "proxy_mode" not in sch_columns:
                    conn.execute(f"ALTER TABLE {t('scheduled_jobs')} ADD COLUMN proxy_mode {pk} NOT NULL DEFAULT 'inherit'")
                if "proxy_id" not in sch_columns:
                    conn.execute(f"ALTER TABLE {t('scheduled_jobs')} ADD COLUMN proxy_id {pk}")
                if "idempotency_key" not in sch_columns:
                    conn.execute(f"ALTER TABLE {t('scheduled_jobs')} ADD COLUMN idempotency_key {pk}")

                rec_columns = adapter.table_columns(conn, "emitted_records")
                if "cache_refs_json" not in rec_columns:
                    conn.execute(f"ALTER TABLE {t('emitted_records')} ADD COLUMN cache_refs_json {l_txt}")
                if "business_key" not in rec_columns:
                    conn.execute(f"ALTER TABLE {t('emitted_records')} ADD COLUMN business_key {pk}")
                if "dedup_scope_key" not in rec_columns:
                    conn.execute(f"ALTER TABLE {t('emitted_records')} ADD COLUMN dedup_scope_key {pk}")

                px_columns = adapter.table_columns(conn, "proxy_profiles")
                adapter.add_column_safe(
                    conn,
                    "proxy_profiles",
                    "source_type",
                    f"{pk} NOT NULL DEFAULT 'static'",
                    existing_columns=px_columns,
                )
                adapter.add_column_safe(
                    conn,
                    "proxy_profiles",
                    "provider_kind",
                    f"{pk} NOT NULL DEFAULT ''",
                    existing_columns=px_columns,
                )
                adapter.add_column_safe(
                    conn,
                    "proxy_profiles",
                    "pool_config_json",
                    l_txt,
                    existing_columns=px_columns,
                    backfill_value="{}",
                )
                adapter.add_column_safe(
                    conn,
                    "proxy_profiles",
                    "encrypted_provider_secrets_json",
                    l_txt,
                    existing_columns=px_columns,
                    backfill_value="{}",
                )

                # Indexes across all 3 engines
                adapter.create_index_safe(conn, "task_runs_status_idx", "task_runs", "status")
                adapter.create_index_safe(conn, "idx_task_runs_schedule_status", "task_runs", "schedule_id, status")
                adapter.create_index_safe(conn, "idx_task_runs_queue_seq", "task_runs", "queue_seq")
                adapter.create_index_safe(conn, "idx_task_runs_rule_started", "task_runs", "rule_id, started_at")
                adapter.create_index_safe(conn, "agent_conversations_rule_idx", "agent_conversations", "rule_id, updated_at")
                adapter.create_index_safe(conn, "idx_scheduled_jobs_due", "scheduled_jobs", "enabled, status, next_run_at")
                adapter.create_index_safe(conn, "idx_scheduled_jobs_rule", "scheduled_jobs", "rule_id")
                adapter.create_unique_index_safe(
                    conn,
                    "ux_scheduled_jobs_idempotency_key",
                    "scheduled_jobs",
                    "idempotency_key",
                    where_sql="idempotency_key IS NOT NULL AND idempotency_key != ''",
                )
                adapter.create_index_safe(conn, "idx_emitted_records_time", "emitted_records", "emitted_at")
                adapter.create_index_safe(conn, "idx_emitted_records_time_idx", "emitted_records", "emitted_at, record_index")
                adapter.create_index_safe(conn, "idx_emitted_records_err", "emitted_records", "has_delivery_error, emitted_at")
                adapter.create_index_safe(conn, "idx_emitted_records_rule_ds", "emitted_records", "rule_id, dataset_name, emitted_at")
                adapter.create_index_safe(conn, "idx_emitted_records_rule_time", "emitted_records", "rule_id, emitted_at, record_index")
                adapter.create_index_safe(conn, "idx_emitted_records_rule_ds_time", "emitted_records", "rule_id, dataset_name, emitted_at, record_index")
                adapter.create_index_safe(conn, "idx_emitted_records_ds_time", "emitted_records", "dataset_name, emitted_at, record_index")
                adapter.create_index_safe(conn, "idx_emitted_records_run", "emitted_records", "run_id, record_index")
                adapter.create_index_safe(conn, "idx_emitted_records_ds_bkey", "emitted_records", "dataset_name, business_key")
                adapter.create_unique_index_safe(
                    conn,
                    "ux_emitted_records_rule_ds_bkey",
                    "emitted_records",
                    "rule_id, dataset_name, business_key",
                    where_sql="business_key IS NOT NULL AND business_key != ''",
                )
                adapter.create_unique_index_safe(
                    conn,
                    "ux_emitted_records_scope_ds_bkey",
                    "emitted_records",
                    "dedup_scope_key, dataset_name, business_key",
                    where_sql="dedup_scope_key IS NOT NULL AND dedup_scope_key != '' AND business_key IS NOT NULL AND business_key != ''",
                )
                adapter.create_unique_index_safe(
                    conn,
                    "ux_rule_snapshots_rule_version",
                    "rule_snapshots",
                    "rule_id, version",
                )
                adapter.create_index_safe(conn, "idx_proxy_profiles_enabled_default", "proxy_profiles", "enabled, is_default")
                adapter.create_index_safe(conn, "idx_proxy_profiles_group", "proxy_profiles", "group_name")

                # SQLite-only historical migrations and normalizations
                conn.execute(
                    f"""
                    UPDATE {t("runtime_profiles")} SET connection_mode = 'local-cdp', last_probe_json = '{{}}'
                    WHERE kind IN ('local-chrome', 'local-edge') AND connection_mode = 'connect'
                    """,
                )
                conn.execute(
                    f"""
                    UPDATE {t("runtime_profiles")} SET connection_mode = 'launch', last_probe_json = '{{}}'
                    WHERE kind = 'cloakbrowser' AND connection_mode != 'launch'
                    """,
                )
                conn.execute(
                    f"""
                    UPDATE {t("runtime_profiles")} SET connection_mode = 'connect', headless = 0
                    WHERE kind = 'extension-bridge' AND (connection_mode != 'connect' OR headless != 0)
                    """,
                )
                for runtime_id, tag in RUNTIME_TAGS.items():
                    conn.execute(
                        f"UPDATE {t('runtime_profiles')} SET tag = ? WHERE id = ? AND tag != ?",
                        (tag, runtime_id, tag),
                    )
                conn.execute(
                    f"""
                    UPDATE {t('runtime_profiles')}
                    SET name = ?, summary = ?
                    WHERE id = 'rt_extension_bridge'
                      AND (name = 'GeeFox 插件连接' OR summary LIKE '%GeeFox%')
                    """,
                    (RUNTIME_NAMES["rt_extension_bridge"], RUNTIME_DESCRIPTIONS["extension-bridge"]),
                )

                if seed_if_empty:
                    count = conn.execute(f"SELECT COUNT(*) FROM {t('runtime_profiles')}").fetchone()[0]
                    if count == 0:
                        self._seed_initial_data(conn, adapter)
                    else:
                        self._ensure_extension_bridge_runtime(conn, adapter)

                if adapter.engine == "sqlite":
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version == 0:
                        self._migrate_task_history(conn)
                    if version < 2:
                        conn.execute(f"UPDATE {t('runtime_profiles')} SET tab_isolation = ?", (TAB_ISOLATION,))
                        for rule_id, _, legacy in _legacy_seed_workflows():
                            row = conn.execute(f"SELECT workflow_json FROM {t('rules')} WHERE id = ?", (rule_id,)).fetchone()
                            if row and json.loads(row["workflow_json"]) == legacy:
                                fixed = _upgrade_sample(legacy)
                                conn.execute(
                                    f"UPDATE {t('rules')} SET name = ?, description = ?, workflow_json = ? WHERE id = ?",
                                    (fixed["name"], fixed["description"], json.dumps(fixed, ensure_ascii=False), rule_id),
                                )
                    if version < 6:
                        conn.execute("PRAGMA user_version = 6")
                adapter.upsert(
                    conn,
                    "schema_meta",
                    ("meta_key",),
                    {"meta_key": "schema_version", "meta_value": "6"},
                )

    def _init_db(self) -> None:
        with self._lock:
            self._ensure_schema_on(self._db, seed_if_empty=True)

    @staticmethod
    def _migrate_task_history(conn: sqlite3.Connection) -> None:
        conn.executemany(
            "DELETE FROM task_runs WHERE run_id = ? AND rule_id = ?",
            (("run_seed01", "rule_hn_hot"), ("run_seed02", "rule_books_paginated"), ("run_seed03", "rule_quotes_cloak")),
        )
        conn.execute(
            """
            UPDATE rules SET last_run_id = NULL, last_run_status = 'idle', last_run_rows = 0, last_run_at = NULL
            WHERE last_run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM task_runs WHERE rule_id = rules.id)
            """
        )
        conn.execute(
            """
            UPDATE rules SET last_run_id = latest.run_id, last_run_status = latest.status,
                last_run_rows = latest.total_rows, last_run_at = latest.started_at
            FROM task_runs AS latest
            WHERE rules.id = latest.rule_id AND latest.rowid IN (SELECT max(rowid) FROM task_runs GROUP BY rule_id)
            """
        )

    def recover_interrupted_tasks(self) -> None:
        now = utc_now_iso()
        reason = "桌面服务在任务执行期间关闭，任务已中断。"
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            active_rows = conn.execute(
                f"""
                SELECT run_id, completed_steps, total_steps, total_rows, datasets_json
                FROM {tbl_tasks}
                WHERE status IN ('running', 'pausing', 'paused')
                """
            ).fetchall()
            for r in active_rows:
                try:
                    datasets = json.loads(r["datasets_json"] or "{}")
                    sample_rows = sum(
                        len(v) for v in datasets.values() if isinstance(v, list)
                    ) if isinstance(datasets, dict) else 0
                except Exception:
                    sample_rows = 0
                total_rows = max(int(r["total_rows"] or 0), sample_rows)
                progress = f"{int(r['completed_steps'] or 0)} / {int(r['total_steps'] or 0)} 步 · 执行中断"
                conn.execute(
                    f"""
                    UPDATE {tbl_tasks}
                    SET status = 'failed', progress_text = ?, total_rows = ?,
                        error_message = ?, finished_at = ?, request_json = NULL
                    WHERE run_id = ?
                    """,
                    (progress, total_rows, reason, now, r["run_id"]),
                )
                conn.execute(
                    f"UPDATE {tbl_rules} SET last_run_status = 'failed', last_run_rows = ? WHERE last_run_id = ?",
                    (total_rows, r["run_id"]),
                )

    def _migrate_runtime_modes(self, conn: DBConnection, adapter: DatabaseAdapter) -> None:
        tbl_rt = adapter.t("runtime_profiles")
        conn.execute(f"ALTER TABLE {tbl_rt} ADD COLUMN connection_mode {adapter.pk_str} NOT NULL DEFAULT 'launch'")
        default_endpoints = {"rt_local_chrome": "http://127.0.0.1:9222", "rt_local_edge": "http://127.0.0.1:9223"}
        for row in conn.execute(f"SELECT * FROM {tbl_rt}").fetchall():
            endpoint = row["cdp_endpoint"].strip()
            previous_probe = json.loads(row["last_probe_json"])
            has_endpoint = endpoint.startswith(("http://", "https://", "ws://", "wss://"))
            use_cdp = has_endpoint and (
                endpoint != default_endpoints.get(row["id"]) or previous_probe.get("mode") == "cdp-attached"
            )
            profile_dir = row["user_data_dir"] or str(self.data_dir / "profiles" / row["id"])
            tag = "开源浏览器" if row["kind"] == "cloakbrowser" else row["tag"]
            features = RUNTIME_FEATURES.get(row["kind"])
            conn.execute(
                f"""
                UPDATE {tbl_rt} SET connection_mode = ?, summary = ?, tag = ?, features_json = ?,
                    tab_isolation = ?, user_data_dir = ?, last_probe_json = '{{}}' WHERE id = ?
                """,
                ("connect" if use_cdp else "launch", RUNTIME_DESCRIPTIONS.get(row["kind"], row["summary"]),
                 tag, json.dumps(features, ensure_ascii=False) if features is not None else row["features_json"],
                 TAB_ISOLATION, profile_dir, row["id"]),
            )

    def _ensure_extension_bridge_runtime(self, conn: DBConnection, adapter: DatabaseAdapter | None = None) -> None:
        adp = adapter or self._db
        tbl_rt = adp.t("runtime_profiles")
        exists = conn.execute(f"SELECT 1 FROM {tbl_rt} WHERE id = 'rt_extension_bridge'").fetchone()
        if exists is not None:
            return
        now = utc_now_iso()
        conn.execute(
            f"""
            INSERT INTO {tbl_rt} (
                id, name, kind, logo_key, tag, is_default, summary, features_json,
                executable_path, connection_mode, cdp_endpoint, user_data_dir, tab_isolation,
                headless, proxy_url, fingerprint_config_json, last_probe_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "rt_extension_bridge",
                RUNTIME_NAMES["rt_extension_bridge"],
                "extension-bridge",
                "geefox",
                RUNTIME_TAGS["rt_extension_bridge"],
                0,
                RUNTIME_DESCRIPTIONS["extension-bridge"],
                json.dumps(RUNTIME_FEATURES["extension-bridge"], ensure_ascii=False),
                "",
                "connect",
                "",
                "",
                TAB_ISOLATION,
                0,
                "",
                json.dumps(normalize_extension_config(None), ensure_ascii=False),
                "{}",
                now,
            ),
        )

    def _seed_initial_data(self, conn: DBConnection, adapter: DatabaseAdapter | None = None) -> None:
        adp = adapter or self._db
        tbl_rt = adp.t("runtime_profiles")
        tbl_rules = adp.t("rules")
        now = utc_now_iso()
        profiles_dir = self.data_dir / "profiles"

        default_runtime_id = select_default_runtime_id(self._browser_installations)
        runtime_defaults = [
            ("rt_local_edge", "local-edge", "edge", RUNTIME_TAGS["rt_local_edge"], int(default_runtime_id == "rt_local_edge"),
             "launch", "http://127.0.0.1:9223", str(profiles_dir / "edge-profile"), 1, "{}"),
            ("rt_local_chrome", "local-chrome", "chrome", RUNTIME_TAGS["rt_local_chrome"], int(default_runtime_id == "rt_local_chrome"),
             "launch", "http://127.0.0.1:9222", str(profiles_dir / "chrome-profile"), 1, "{}"),
            ("rt_cloakbrowser", "cloakbrowser", "cloak", RUNTIME_TAGS["rt_cloakbrowser"], int(default_runtime_id == "rt_cloakbrowser"),
             "launch", "", str(profiles_dir / "cloak-profile-01"), 1, "{}"),
            ("rt_extension_bridge", "extension-bridge", "geefox", RUNTIME_TAGS["rt_extension_bridge"], int(default_runtime_id == "rt_extension_bridge"),
             "connect", "", "", 0, json.dumps(normalize_extension_config(None), ensure_ascii=False)),
        ]
        runtimes = [
            {
                "id": runtime_id, "name": RUNTIME_NAMES[runtime_id], "kind": kind, "logo_key": logo, "tag": tag, "is_default": default,
                "summary": RUNTIME_DESCRIPTIONS[kind],
                "features": RUNTIME_FEATURES[kind],
                "executable_path": "",
                "connection_mode": conn_mode,
                "cdp_endpoint": endpoint,
                "user_data_dir": user_data_dir,
                "tab_isolation": TAB_ISOLATION,
                "headless": headless_flag,
                "proxy_url": "",
                "fingerprint_config_json": fp_json,
            }
            for runtime_id, kind, logo, tag, default, conn_mode, endpoint, user_data_dir, headless_flag, fp_json in runtime_defaults
        ]

        for rt in runtimes:
            conn.execute(
                f"""
                INSERT INTO {tbl_rt} (
                    id, name, kind, logo_key, tag, is_default, summary, features_json,
                    executable_path, connection_mode, cdp_endpoint, user_data_dir, tab_isolation,
                    headless, proxy_url, fingerprint_config_json, last_probe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rt["id"],
                    rt["name"],
                    rt["kind"],
                    rt["logo_key"],
                    rt["tag"],
                    rt["is_default"],
                    rt["summary"],
                    json.dumps(rt["features"], ensure_ascii=False),
                    rt["executable_path"],
                    rt["connection_mode"],
                    rt["cdp_endpoint"],
                    rt["user_data_dir"],
                    rt["tab_isolation"],
                    rt["headless"],
                    rt["proxy_url"],
                    rt["fingerprint_config_json"],
                    "{}",
                    now,
                ),
            )

        for rule_id, runtime_id, workflow in _seed_workflows():
            conn.execute(
                f"""
                INSERT INTO {tbl_rules} (id, name, description, target_domain, runtime_id, node_count,
                    workflow_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rule_id, workflow["name"], workflow.get("description", ""), extract_target_domain(workflow),
                 runtime_id, len(workflow["nodes"]), json.dumps(workflow, ensure_ascii=False), now, now),
            )

    def list_runtimes(self) -> list[dict[str, Any]]:
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {tbl_rt}
                ORDER BY CASE id
                    WHEN 'rt_local_edge' THEN 0
                    WHEN 'rt_local_chrome' THEN 1
                    WHEN 'rt_cloakbrowser' THEN 2
                    ELSE 3
                END, id ASC
                """
            ).fetchall()
            return [self._row_to_runtime(r) for r in rows]

    def get_runtime(self, runtime_id: str | None = None) -> dict[str, Any]:
        if runtime_id == "rt_none":
            return {
                "id": "rt_none",
                "name": "无浏览器引擎 (HTTP/Python)",
                "kind": "none",
                "logoKey": "none",
                "tag": "无浏览器",
                "isDefault": False,
                "summary": "纯 HTTP / Python / 数据库 / 缓存数据流，无需浏览器二进制。",
                "features": ["无浏览器", "HTTP/API", "低资源占用"],
                "executablePath": "",
                "connectionMode": "none",
                "cdpEndpoint": "",
                "userDataDir": "",
                "tabIsolation": "",
                "headless": True,
                "proxyUrl": "",
                "fingerprintConfig": {},
                "extensionConfig": {},
                "installation": {"installed": True, "executablePath": None},
                "lastProbe": {"status": "online"},
            }
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            if runtime_id:
                row = conn.execute(f"SELECT * FROM {tbl_rt} WHERE id = ?", (runtime_id,)).fetchone()
                if row:
                    return self._row_to_runtime(row)
                raise KeyError(f"Runtime profile '{runtime_id}' not found.")
            row = conn.execute(f"SELECT * FROM {tbl_rt} WHERE is_default = 1 LIMIT 1").fetchone()
            if not row:
                row = conn.execute(f"SELECT * FROM {tbl_rt} LIMIT 1").fetchone()
            return self._row_to_runtime(row)

    def set_default_runtime(self, runtime_id: str) -> list[dict[str, Any]]:
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            exists = conn.execute(f"SELECT 1 FROM {tbl_rt} WHERE id = ?", (runtime_id,)).fetchone()
            if not exists:
                raise KeyError(f"Runtime profile '{runtime_id}' not found.")
            conn.execute(f"UPDATE {tbl_rt} SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END", (runtime_id,))
        return self.list_runtimes()

    def update_runtime(self, runtime_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(f"SELECT * FROM {tbl_rt} WHERE id = ?", (runtime_id,)).fetchone()
            if not cur:
                raise KeyError(f"Runtime profile '{runtime_id}' not found.")
            exe = str(patch.get("executablePath", cur["executable_path"]))
            mode = runtime_connection_mode(cur["kind"], str(patch.get("connectionMode", cur["connection_mode"])))
            cdp = str(patch.get("cdpEndpoint", cur["cdp_endpoint"]))
            udd = str(patch.get("userDataDir", cur["user_data_dir"]))
            iso = str(patch.get("tabIsolation", cur["tab_isolation"]))
            headless = 0 if cur["kind"] == "extension-bridge" else int(bool(patch.get("headless", bool(cur["headless"]))))
            proxy = str(patch.get("proxyUrl", cur["proxy_url"]))

            raw_cur_fp = cur["fingerprint_config_json"] if "fingerprint_config_json" in cur.keys() else "{}"
            try:
                cur_fp_dict = json.loads(raw_cur_fp or "{}")
            except (TypeError, ValueError):
                cur_fp_dict = {}
            cur_fp_norm = normalize_fingerprint_config(cur_fp_dict) if cur["kind"] == "cloakbrowser" else None
            cur_ext_norm = normalize_extension_config(cur_fp_dict) if cur["kind"] == "extension-bridge" else None
            fp_json = raw_cur_fp or "{}"
            fp_changed = False
            next_fp_norm = cur_fp_norm
            next_ext_norm = cur_ext_norm
            if cur["kind"] == "cloakbrowser" and isinstance(patch.get("fingerprintConfig"), dict):
                next_fp_norm = normalize_fingerprint_config(patch["fingerprintConfig"])
                if next_fp_norm != cur_fp_norm:
                    fp_changed = True
                    fp_json = json.dumps(next_fp_norm, ensure_ascii=False)
            elif cur["kind"] == "extension-bridge":
                ext_patch = patch.get("extensionConfig") if isinstance(patch.get("extensionConfig"), dict) else patch.get("fingerprintConfig")
                if isinstance(ext_patch, dict):
                    next_ext_norm = normalize_extension_config(ext_patch)
                    if next_ext_norm != cur_ext_norm or not raw_cur_fp or raw_cur_fp == "{}":
                        fp_changed = True
                        fp_json = json.dumps(next_ext_norm, ensure_ascii=False)

            provider = create_provider_from_profile({
                "kind": cur["kind"], "connectionMode": mode, "executablePath": exe,
                "cdpEndpoint": cdp, "userDataDir": udd,
                "fingerprintConfig": next_fp_norm,
                "extensionConfig": next_ext_norm,
            }, data_dir=self.data_dir)
            provider.validate()
            changed = (
                exe != cur["executable_path"]
                or mode != cur["connection_mode"]
                or cdp != cur["cdp_endpoint"]
                or udd != cur["user_data_dir"]
                or iso != cur["tab_isolation"]
                or headless != int(bool(cur["headless"]))
                or proxy != cur["proxy_url"]
                or fp_changed
            )
            if changed:
                conn.execute(
                    f"""
                    UPDATE {tbl_rt}
                    SET executable_path = ?, connection_mode = ?, cdp_endpoint = ?, user_data_dir = ?,
                        tab_isolation = ?, headless = ?, proxy_url = ?, fingerprint_config_json = ?,
                        last_probe_json = '{{}}', updated_at = ?
                    WHERE id = ?
                    """,
                    (exe, mode, cdp, udd, iso, headless, proxy, fp_json, utc_now_iso(), runtime_id),
                )
        self.refresh_browser_installations()
        return self.get_runtime(runtime_id)

    def clear_stale_executable_path(self, runtime_id: str) -> None:
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(f"SELECT executable_path FROM {tbl_rt} WHERE id = ?", (runtime_id,)).fetchone()
            if not cur:
                return
            exe = str(cur["executable_path"] or "").strip()
            if exe and not browser_executable_file(exe):
                conn.execute(
                    f"UPDATE {tbl_rt} SET executable_path = '', last_probe_json = '{{}}', updated_at = ? WHERE id = ?",
                    (utc_now_iso(), runtime_id),
                )

    async def probe_runtime(
        self,
        runtime_id: str,
        *,
        live_launch: bool = False,
        pool: DesktopBrowserPool | None = None,
        extension_hub: Any = None,
    ) -> dict[str, Any]:
        rt = self.get_runtime(runtime_id)
        report = await probe_browser_profile(
            rt,
            live_launch=live_launch,
            pool=pool,
            data_dir=self.data_dir,
            extension_hub=extension_hub,
        )
        tbl_rt = self._db.t("runtime_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE {tbl_rt} SET last_probe_json = ? WHERE id = ? AND updated_at = ?",
                (json.dumps(report, ensure_ascii=False), rt["id"], rt["updatedAt"]),
            )
        return self.get_runtime(rt["id"])

    def _row_to_runtime(self, row: sqlite3.Row) -> dict[str, Any]:
        kind = row["kind"]
        features = RUNTIME_FEATURES.get(kind)
        discovered = self._browser_installations.get(kind)
        installation = None
        if discovered is not None:
            configured = row["executable_path"].strip()
            configured_file = browser_executable_file(configured) if configured else None
            executable = configured_file or discovered["executablePath"]
            installation = {
                "installed": executable is not None,
                "executablePath": executable,
                "configuredPathMissing": bool(configured and not configured_file),
                "packageInstalled": discovered.get("packageInstalled", False),
            }
        fingerprint_config = None
        extension_config = None
        persistent_seed = None
        if kind == "cloakbrowser":
            raw_fp = row["fingerprint_config_json"] if "fingerprint_config_json" in row.keys() else "{}"
            try:
                parsed_fp = json.loads(raw_fp or "{}")
            except (TypeError, ValueError):
                parsed_fp = {}
            fingerprint_config = normalize_fingerprint_config(parsed_fp)
            try:
                udd_str = str(row["user_data_dir"] or "").strip()
                if udd_str:
                    persistent_seed = read_profile_seed(Path(udd_str).expanduser())
            except OSError:
                persistent_seed = None
        elif kind == "extension-bridge":
            raw_ext = row["fingerprint_config_json"] if "fingerprint_config_json" in row.keys() else "{}"
            try:
                parsed_ext = json.loads(raw_ext or "{}")
            except (TypeError, ValueError):
                parsed_ext = {}
            extension_config = normalize_extension_config(parsed_ext)
        return {
            "id": row["id"],
            "name": RUNTIME_NAMES.get(row["id"], row["name"]),
            "kind": row["kind"],
            "logoKey": row["logo_key"],
            "tag": RUNTIME_TAGS.get(row["id"], row["tag"]),
            "isDefault": bool(row["is_default"]),
            "summary": RUNTIME_DESCRIPTIONS.get(row["kind"], row["summary"]),
            "features": list(features) if features is not None else json.loads(row["features_json"]),
            "executablePath": row["executable_path"],
            "connectionMode": row["connection_mode"],
            "cdpEndpoint": row["cdp_endpoint"],
            "userDataDir": row["user_data_dir"],
            "tabIsolation": row["tab_isolation"],
            "headless": False if kind == "extension-bridge" else bool(row["headless"]),
            "proxyUrl": row["proxy_url"],
            "fingerprintConfig": fingerprint_config,
            "extensionConfig": extension_config,
            "persistentSeed": persistent_seed,
            "probe": json.loads(row["last_probe_json"]),
            "installation": installation,
            "updatedAt": row["updated_at"],
        }

    def list_rules(self) -> list[dict[str, Any]]:
        runtimes = {r["id"]: r for r in self.list_runtimes()}
        default_rt = next((r for r in runtimes.values() if r["isDefault"]), None)
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            summaries = self._rule_schedule_summaries(conn)
            rows = conn.execute(f"SELECT * FROM {tbl_rules} ORDER BY updated_at DESC").fetchall()
            return [self._row_to_rule(r, runtimes, default_rt, summaries.get(r["id"])) for r in rows]

    def get_rule(self, rule_id: str) -> dict[str, Any]:
        runtimes = {r["id"]: r for r in self.list_runtimes()}
        default_rt = next((r for r in runtimes.values() if r["isDefault"]), None)
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT * FROM {tbl_rules} WHERE id = ?", (rule_id,)).fetchone()
            if not row:
                raise KeyError(f"Rule '{rule_id}' not found.")
            summaries = self._rule_schedule_summaries(conn, rule_id=rule_id)
            return self._row_to_rule(row, runtimes, default_rt, summaries.get(rule_id))

    def save_rule(
        self,
        workflow: dict[str, Any],
        runtime_id: str | None = None,
        *,
        expected_version: int | None = None,
        snapshot_note: str = "",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        is_code = is_code_flow_workflow(workflow)
        is_managed_code = is_managed_browser_code_flow(workflow)
        if is_code:
            validate_no_secret_input_defaults(workflow)
        flow_kind = "code" if is_code else "graph"
        rule_id = str(workflow.get("id") or "").strip() or f"rule_{uuid.uuid4().hex[:12]}"
        workflow["id"] = rule_id
        name = str(workflow.get("name") or "").strip() or "未命名流程"
        workflow["name"] = name
        desc = str(workflow.get("description") or "").strip()
        domain = extract_target_domain(workflow)
        node_count = 0 if is_code else len(workflow.get("nodes", []))
        if is_code and not is_managed_code:
            default_rt = self.get_runtime("rt_none")
        elif is_code and is_managed_code:
            explicit_rt = runtime_id if (runtime_id and runtime_id != "rt_none") else None
            default_rt = self.get_runtime(explicit_rt)
        else:
            default_rt = self.get_runtime(runtime_id)
        tbl_rules = self._db.t("rules")
        tbl_snaps = self._db.t("rule_snapshots")
        wf_json = json.dumps(workflow, ensure_ascii=False)

        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            existing = conn.execute(f"SELECT * FROM {tbl_rules} WHERE id = ?", (rule_id,)).fetchone()
            if is_code and not is_managed_code:
                effective_rt_id = "rt_none"
            elif is_code and is_managed_code:
                if runtime_id and runtime_id != "rt_none":
                    effective_rt_id = default_rt["id"]
                elif existing and existing["runtime_id"] and existing["runtime_id"] != "rt_none":
                    try:
                        effective_rt_id = self.get_runtime(existing["runtime_id"])["id"]
                    except KeyError:
                        effective_rt_id = default_rt["id"]
                else:
                    effective_rt_id = default_rt["id"]
            else:
                effective_rt_id = runtime_id or (existing["runtime_id"] if existing else default_rt["id"])
            if existing:
                try:
                    current_version = int(existing["version"] if existing["version"] is not None else 1)
                except (KeyError, IndexError, TypeError, ValueError):
                    current_version = 1
                if expected_version is not None and current_version != expected_version:
                    raise RuleVersionConflictError(rule_id, current_version, expected_version)
                next_version = current_version + 1
                cur = conn.execute(
                    f"""
                    UPDATE {tbl_rules}
                    SET name = ?, description = ?, target_domain = ?, runtime_id = ?,
                        node_count = ?, workflow_json = ?, flow_kind = ?, version = ?, updated_at = ?
                    WHERE id = ? AND version = ?
                    """,
                    (
                        name,
                        desc,
                        domain,
                        effective_rt_id,
                        node_count,
                        wf_json,
                        flow_kind,
                        next_version,
                        now,
                        rule_id,
                        current_version,
                    ),
                )
                if cur.rowcount == 0:
                    fresh = conn.execute(f"SELECT version FROM {tbl_rules} WHERE id = ?", (rule_id,)).fetchone()
                    fresh_ver = int(fresh["version"]) if fresh and fresh["version"] is not None else current_version
                    raise RuleVersionConflictError(
                        rule_id,
                        fresh_ver,
                        expected_version if expected_version is not None else current_version,
                    )
                saved_version = next_version

                # When transitioning a legacy graph rule into a Code Flow, preserve an
                # immutable snapshot of the original pre-migration graph version first.
                try:
                    prev_kind = str(existing["flow_kind"] or "graph").strip() or "graph"
                except (KeyError, IndexError, TypeError):
                    prev_kind = "graph"
                if is_code and prev_kind != "code":
                    has_prev_snap = conn.execute(
                        f"SELECT 1 FROM {tbl_snaps} WHERE rule_id = ? AND version = ? LIMIT 1",
                        (rule_id, current_version),
                    ).fetchone()
                    if has_prev_snap is None:
                        conn.execute(
                            f"""
                            INSERT INTO {tbl_snaps} (
                                id, rule_id, version, flow_kind, name, description,
                                workflow_json, note, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                f"snap_{uuid.uuid4().hex[:12]}",
                                rule_id,
                                current_version,
                                prev_kind,
                                str(existing["name"] or rule_id)[:240],
                                str(existing["description"] or ""),
                                str(existing["workflow_json"] or "{}"),
                                "迁移前旧版流程自动快照",
                                str(existing["updated_at"] or now),
                            ),
                        )
            else:
                if expected_version is not None and expected_version != 0:
                    raise RuleVersionConflictError(rule_id, 0, expected_version)
                conn.execute(
                    f"""
                    INSERT INTO {tbl_rules} (
                        id, name, description, target_domain, runtime_id, node_count,
                        last_run_id, last_run_status, last_run_rows, last_run_at,
                        workflow_json, flow_kind, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'idle', 0, NULL, ?, ?, 1, ?, ?)
                    """,
                    (
                        rule_id,
                        name,
                        desc,
                        domain,
                        effective_rt_id,
                        node_count,
                        wf_json,
                        flow_kind,
                        now,
                        now,
                    ),
                )
                saved_version = 1

            if is_code:
                snap_id = f"snap_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    f"""
                    INSERT INTO {tbl_snaps} (
                        id, rule_id, version, flow_kind, name, description,
                        workflow_json, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        snap_id,
                        rule_id,
                        saved_version,
                        flow_kind,
                        name[:240],
                        desc,
                        wf_json,
                        str(snapshot_note or "")[:240],
                        now,
                    ),
                )
        self._invalidate_emitted_summary()
        self._notify_change("rules", "saved", rule_id, {"name": name, "flowKind": flow_kind, "version": saved_version})
        return self.get_rule(rule_id)

    def list_rule_snapshots(self, rule_id: str) -> list[dict[str, Any]]:
        tbl_snaps = self._db.t("rule_snapshots")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM {tbl_snaps}
                WHERE rule_id = ?
                ORDER BY version DESC
                """,
                (rule_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "ruleId": r["rule_id"],
                "version": int(r["version"]),
                "flowKind": r["flow_kind"] or "code",
                "name": r["name"],
                "description": r["description"],
                "note": r["note"] or "",
                "workflow": read_workflow(r["workflow_json"]),
                "createdAt": r["created_at"],
            }
            for r in rows
        ]

    def get_rule_snapshot(self, rule_id: str, version: int) -> dict[str, Any]:
        tbl_snaps = self._db.t("rule_snapshots")
        with self._lock, closing(self._connect()) as conn:
            r = conn.execute(
                f"SELECT * FROM {tbl_snaps} WHERE rule_id = ? AND version = ?",
                (rule_id, int(version)),
            ).fetchone()
        if r is None:
            raise KeyError(f"Snapshot v{version} for rule '{rule_id}' not found.")
        return {
            "id": r["id"],
            "ruleId": r["rule_id"],
            "version": int(r["version"]),
            "flowKind": r["flow_kind"] or "code",
            "name": r["name"],
            "description": r["description"],
            "note": r["note"] or "",
            "workflow": read_workflow(r["workflow_json"]),
            "createdAt": r["created_at"],
        }

    def rollback_rule_snapshot(self, rule_id: str, version: int) -> dict[str, Any]:
        snapshot = self.get_rule_snapshot(rule_id, version)
        wf = deepcopy(snapshot["workflow"])
        wf["id"] = rule_id
        if not wf.get("name"):
            wf["name"] = snapshot["name"]
        target_rt = "rt_none" if (is_code_flow_workflow(wf) and not is_managed_browser_code_flow(wf)) else None
        return self.save_rule(wf, runtime_id=target_rt, snapshot_note=f"回滚至 v{int(version)}")

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(f"DELETE FROM {self._db.t('agent_conversations')} WHERE rule_id = ?", (rule_id,))
            conn.execute(f"DELETE FROM {self._db.t('missed_schedule_alerts')} WHERE rule_id = ?", (rule_id,))
            conn.execute(f"DELETE FROM {self._db.t('scheduled_jobs')} WHERE rule_id = ?", (rule_id,))
            conn.execute(f"DELETE FROM {self._db.t('rule_snapshots')} WHERE rule_id = ?", (rule_id,))
            cur = conn.execute(f"DELETE FROM {self._db.t('rules')} WHERE id = ?", (rule_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self._invalidate_emitted_summary()
            self._notify_change("rules", "deleted", rule_id)
        return deleted

    def _rule_schedule_summaries(self, conn: DBConnection, *, rule_id: str | None = None) -> dict[str, dict[str, Any]]:
        tbl_sch = self._db.t("scheduled_jobs")
        where = "WHERE rule_id = ?" if rule_id else ""
        params: tuple[Any, ...] = (rule_id,) if rule_id else ()
        rows = conn.execute(
            f"""
            SELECT rule_id, enabled, status, next_run_at, summary_text
            FROM {tbl_sch}
            {where}
            ORDER BY CASE WHEN next_run_at IS NULL THEN 1 ELSE 0 END, next_run_at ASC
            """,
            params,
        ).fetchall()
        summaries: dict[str, dict[str, Any]] = {}
        for r in rows:
            rid = r["rule_id"]
            item = summaries.setdefault(
                rid,
                {
                    "totalScheduleCount": 0,
                    "activeScheduleCount": 0,
                    "nextScheduledRunAt": None,
                    "nextScheduleSummary": None,
                },
            )
            item["totalScheduleCount"] += 1
            if bool(r["enabled"]) and r["status"] == "active":
                item["activeScheduleCount"] += 1
                if item["nextScheduledRunAt"] is None and r["next_run_at"]:
                    item["nextScheduledRunAt"] = r["next_run_at"]
                    item["nextScheduleSummary"] = r["summary_text"] or None
        return summaries

    @staticmethod
    def _row_to_rule(
        row: sqlite3.Row,
        runtimes: dict[str, dict[str, Any]],
        default_rt: dict[str, Any] | None,
        schedule_summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        workflow = read_workflow(row["workflow_json"])
        try:
            raw_flow_kind = str(row["flow_kind"] or "").strip()
        except (KeyError, IndexError, TypeError):
            raw_flow_kind = ""
        flow_kind = "code" if (raw_flow_kind == "code" or is_code_flow_workflow(workflow)) else "graph"
        if flow_kind == "code":
            if is_managed_browser_code_flow(workflow):
                stored_rt_id = row["runtime_id"]
                rt = (
                    (runtimes.get(stored_rt_id) if stored_rt_id and stored_rt_id != "rt_none" else None)
                    or default_rt
                    or {
                        "id": "rt_local_chrome", "name": RUNTIME_NAMES["rt_local_chrome"], "logoKey": "chrome",
                    }
                )
            else:
                rt = {
                    "id": "rt_none",
                    "name": "无浏览器引擎 (HTTP/Python)",
                    "logoKey": "none",
                }
        elif row["runtime_id"] == "rt_none":
            rt = {
                "id": "rt_none",
                "name": "无浏览器引擎 (HTTP/Python)",
                "logoKey": "none",
            }
        else:
            rt = default_rt or runtimes.get(row["runtime_id"]) or {
                "id": "rt_local_chrome", "name": RUNTIME_NAMES["rt_local_chrome"], "logoKey": "chrome",
            }
        summary = schedule_summary or {}
        try:
            rule_version = int(row["version"] if row["version"] is not None else 1)
        except (KeyError, IndexError, TypeError, ValueError):
            rule_version = 1
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"],
            "targetDomain": row["target_domain"],
            "flowKind": flow_kind,
            "runtimeId": rt["id"],
            "runtimeName": rt["name"],
            "runtimeLogoKey": rt.get("logoKey", "chrome"),
            "nodeCount": row["node_count"],
            "version": rule_version,
            "lastRunId": row["last_run_id"],
            "lastRunStatus": row["last_run_status"],
            "lastRunRows": row["last_run_rows"],
            "lastRunAt": row["last_run_at"],
            "activeScheduleCount": summary.get("activeScheduleCount", 0),
            "totalScheduleCount": summary.get("totalScheduleCount", 0),
            "nextScheduledRunAt": summary.get("nextScheduledRunAt"),
            "nextScheduleSummary": summary.get("nextScheduleSummary"),
            "workflow": workflow,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_tasks(self) -> list[dict[str, Any]]:
        return self.task_page()["tasks"]

    def max_parallel_tasks(self) -> int:
        tbl = self._db.t("desktop_settings")
        kcol = self._db._ident("key")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT value FROM {tbl} WHERE {kcol} = 'task_parallelism'").fetchone()
            return max(1, min(MAX_TASK_PARALLELISM, row["value"])) if row else DEFAULT_TASK_PARALLELISM

    def set_max_parallel_tasks(self, value: int) -> None:
        if not 1 <= value <= MAX_TASK_PARALLELISM:
            raise ValueError("任务并发上限超出范围。")
        with self._lock, closing(self._connect()) as conn, conn:
            self._db.upsert(conn, "desktop_settings", ("key",), {"key": "task_parallelism", "value": int(value)})

    def capture_step_screenshots(self) -> bool:
        tbl = self._db.t("desktop_settings")
        kcol = self._db._ident("key")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT value FROM {tbl} WHERE {kcol} = 'capture_step_screenshots'").fetchone()
            return bool(row["value"]) if row is not None else DEFAULT_CAPTURE_STEP_SCREENSHOTS

    def set_capture_step_screenshots(self, enabled: bool) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            self._db.upsert(
                conn,
                "desktop_settings",
                ("key",),
                {"key": "capture_step_screenshots", "value": 1 if enabled else 0},
            )

    @staticmethod
    def _coerce_scheduler_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
        merged = {**DEFAULT_SCHEDULER_SETTINGS, **(raw if isinstance(raw, dict) else {})}
        policy = merged.get("recurringMisfirePolicy")
        if policy not in VALID_RECURRING_MISFIRE_POLICIES:
            policy = DEFAULT_SCHEDULER_SETTINGS["recurringMisfirePolicy"]
        grace = merged.get("misfireGraceMinutes")
        if isinstance(grace, bool) or not isinstance(grace, int) or not (0 <= grace <= 10080):
            grace = DEFAULT_SCHEDULER_SETTINGS["misfireGraceMinutes"]
        delay = merged.get("startupCatchupDelaySec")
        if isinstance(delay, bool) or not isinstance(delay, int) or not (0 <= delay <= 300):
            delay = DEFAULT_SCHEDULER_SETTINGS["startupCatchupDelaySec"]
        return {
            "recurringMisfirePolicy": policy,
            "misfireGraceMinutes": grace,
            "detectSleepWakeMisfire": bool(merged.get("detectSleepWakeMisfire")),
            "startupCatchupDelaySec": delay,
        }

    def get_or_create_extension_pair_token(self) -> str:
        tbl = self._db.t("desktop_preferences")
        kcol = self._db._ident("key")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                f"SELECT value_json FROM {tbl} WHERE {kcol} = 'extension_pair_token'"
            ).fetchone()
            if row is not None:
                try:
                    parsed = json.loads(row["value_json"])
                    token = str((parsed or {}).get("token") or "").strip()
                    if token:
                        return token
                except Exception:
                    pass
            token = secrets.token_urlsafe(32)
            self._db.upsert(
                conn,
                "desktop_preferences",
                ("key",),
                {"key": "extension_pair_token", "value_json": json.dumps({"token": token})},
            )
            return token

    def scheduler_settings(self) -> dict[str, Any]:
        tbl = self._db.t("desktop_preferences")
        kcol = self._db._ident("key")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT value_json FROM {tbl} WHERE {kcol} = 'scheduler_policy'"
            ).fetchone()
        if row is None:
            return dict(DEFAULT_SCHEDULER_SETTINGS)
        try:
            parsed = json.loads(row["value_json"])
        except Exception:
            parsed = None
        return self._coerce_scheduler_settings(parsed)

    def set_scheduler_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        candidate = {**self.scheduler_settings(), **(patch or {})}
        policy = candidate.get("recurringMisfirePolicy")
        if policy not in VALID_RECURRING_MISFIRE_POLICIES:
            raise ValueError("周期计划离线错过策略无效。")
        grace = candidate.get("misfireGraceMinutes")
        if isinstance(grace, bool) or not isinstance(grace, int) or not (0 <= grace <= 10080):
            raise ValueError("自动补跑宽限时长必须为 0–10080 的整数分钟。")
        sleep_wake = candidate.get("detectSleepWakeMisfire")
        if not isinstance(sleep_wake, bool):
            raise ValueError("休眠唤醒迟到检测开关必须为布尔值。")
        delay = candidate.get("startupCatchupDelaySec")
        if isinstance(delay, bool) or not isinstance(delay, int) or not (0 <= delay <= 300):
            raise ValueError("启动/唤醒补跑缓冲延迟必须为 0–300 的整数秒。")
        cleaned = {
            "recurringMisfirePolicy": policy,
            "misfireGraceMinutes": grace,
            "detectSleepWakeMisfire": sleep_wake,
            "startupCatchupDelaySec": delay,
        }
        with self._lock, closing(self._connect()) as conn, conn:
            self._db.upsert(
                conn,
                "desktop_preferences",
                ("key",),
                {"key": "scheduler_policy", "value_json": json.dumps(cleaned, ensure_ascii=False)},
            )
        return cleaned

    def task_page(
        self,
        *,
        page: int = 1,
        page_size: int = 30,
        query: str = "",
        status: str | None = None,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        query = query.strip().lower()
        clean_rule_id = str(rule_id or "").strip()
        tbl_tasks = self._db.t("task_runs")
        criteria: list[str] = []
        parameters: list[str] = []
        if query:
            pat = self._db.escape_like(query)
            sched_expr = self._db.like_expr("coalesce(schedule_name, '')")
            criteria.append(
                f"({self._db.like_expr('run_id')} OR {self._db.like_expr('rule_name')} "
                f"OR {self._db.like_expr('runtime_name')} OR {sched_expr})"
            )
            parameters.extend((pat, pat, pat, pat))
        if status is not None:
            criteria.append("status = ?")
            parameters.append(status)
        if clean_rule_id:
            criteria.append("rule_id = ?")
            parameters.append(clean_rule_id)
        where = f"WHERE {' AND '.join(criteria)}" if criteria else ""
        with self._lock, closing(self._connect()) as conn, conn:
            stats = conn.execute(
                f"""
                SELECT count(*) AS total,
                    coalesce(sum(case when status in ('running', 'pausing') then 1 else 0 end), 0) AS running,
                    coalesce(sum(case when status = 'paused' then 1 else 0 end), 0) AS paused,
                    coalesce(sum(case when status = 'queued' then 1 else 0 end), 0) AS queued,
                    coalesce(sum(case when status = 'completed' then 1 else 0 end), 0) AS completed,
                    coalesce(sum(case when status = 'failed' then 1 else 0 end), 0) AS failed,
                    coalesce(sum(total_rows), 0) AS totalRows FROM {tbl_tasks}
                """
            ).fetchone()
            stats_dict = {
                "total": int(stats["total"] or 0),
                "running": int(stats["running"] or 0),
                "paused": int(stats["paused"] or 0),
                "queued": int(stats["queued"] or 0),
                "completed": int(stats["completed"] or 0),
                "failed": int(stats["failed"] or 0),
                "totalRows": int(stats["totalRows"] or 0),
            }
            total = int(conn.execute(f"SELECT count(*) FROM {tbl_tasks} {where}", parameters).fetchone()[0] or 0) if criteria else stats_dict["total"]
            page = min(page, max(1, (total + page_size - 1) // page_size))
            rows = conn.execute(
                f"""
                SELECT run_id, rule_id, rule_name, flow_kind, runtime_id, runtime_name, status,
                       progress_text, total_steps, completed_steps, total_rows,
                       duration_ms, error_message, started_at, execution_started_at, finished_at,
                       trigger_source, schedule_id, schedule_name, proxy_mode, proxy_id, proxy_name,
                       CASE WHEN status = 'queued' THEN (SELECT count(*) FROM {tbl_tasks} AS earlier
                           WHERE earlier.status = 'queued' AND earlier.queue_seq <= {tbl_tasks}.queue_seq) END AS queue_position
                FROM {tbl_tasks} {where}
                ORDER BY CASE WHEN status IN ('running', 'pausing', 'paused') THEN 0 WHEN status = 'queued' THEN 1 ELSE 2 END,
                         CASE WHEN status = 'queued' THEN queue_seq END, started_at DESC, queue_seq DESC
                LIMIT ? OFFSET ?
                """,
                (*parameters, page_size, (page - 1) * page_size),
            ).fetchall()
            tasks = [
                {
                    "runId": r["run_id"],
                    "ruleId": r["rule_id"],
                    "ruleName": r["rule_name"],
                    "flowKind": r["flow_kind"] or "graph",
                    "runtimeId": r["runtime_id"],
                    "runtimeName": r["runtime_name"],
                    "status": r["status"],
                    "progressText": r["progress_text"],
                    "totalSteps": r["total_steps"],
                    "completedSteps": r["completed_steps"],
                    "totalRows": r["total_rows"],
                    "durationMs": r["duration_ms"],
                    "errorMessage": r["error_message"],
                    "triggerSource": r["trigger_source"] or "manual",
                    "scheduleId": r["schedule_id"],
                    "scheduleName": r["schedule_name"],
                    "proxyMode": r["proxy_mode"] or "inherit",
                    "proxyId": r["proxy_id"],
                    "proxyName": r["proxy_name"],
                    "queuedAt": r["started_at"],
                    "startedAt": r["execution_started_at"],
                    "queuePosition": r["queue_position"],
                    "finishedAt": r["finished_at"],
                }
                for r in rows
            ]
            return {"tasks": tasks, "page": page, "pageSize": page_size, "total": total, "stats": stats_dict,
                    "maxParallel": self.max_parallel_tasks(), "captureStepScreenshots": self.capture_step_screenshots()}

    def get_task(self, run_id: str) -> dict[str, Any]:
        tbl_tasks = self._db.t("task_runs")
        with self._lock, closing(self._connect()) as conn, conn:
            r = conn.execute(
                f"""SELECT *, CASE WHEN status = 'queued' THEN (SELECT count(*) FROM {tbl_tasks} AS earlier
                       WHERE earlier.status = 'queued' AND earlier.queue_seq <= {tbl_tasks}.queue_seq) END AS queue_position
                   FROM {tbl_tasks} WHERE run_id = ?""", (run_id,),
            ).fetchone()
            if not r:
                raise KeyError(f"Task run '{run_id}' not found.")
            wf_snapshot = read_workflow(r["workflow_snapshot_json"])
            is_code = is_code_flow_workflow(wf_snapshot)
            traces = json.loads(r["traces_json"])
            try:
                raw_diag = r["diagnostics_json"]
            except (KeyError, IndexError, TypeError):
                raw_diag = None
            try:
                diagnostics = json.loads(raw_diag) if raw_diag else {}
                if not isinstance(diagnostics, dict):
                    diagnostics = {}
            except Exception:
                diagnostics = {}
            result_obj = {
                "runId": r["run_id"],
                "ruleId": r["rule_id"],
                "ruleName": r["rule_name"],
                "flowKind": "code" if is_code else "graph",
                "runtimeId": r["runtime_id"],
                "runtimeName": r["runtime_name"],
                "status": r["status"],
                "progressText": r["progress_text"],
                "totalSteps": r["total_steps"],
                "completedSteps": r["completed_steps"],
                "totalRows": r["total_rows"],
                "durationMs": r["duration_ms"],
                "errorMessage": r["error_message"],
                "triggerSource": r["trigger_source"] or "manual",
                "scheduleId": r["schedule_id"],
                "scheduleName": r["schedule_name"],
                "proxyMode": r["proxy_mode"] or "inherit",
                "proxyId": r["proxy_id"],
                "proxyName": r["proxy_name"],
                "workflowSnapshot": wf_snapshot,
                "traces": traces,
                "stages": traces if is_code else [],
                "datasets": json.loads(r["datasets_json"]),
                "datasetCounts": dict(diagnostics.get("datasetCounts") or {}),
                "logs": list(diagnostics.get("logs") or []),
                "diagnostics": diagnostics,
                "queuedAt": r["started_at"],
                "startedAt": r["execution_started_at"],
                "queuePosition": r["queue_position"],
                "finishedAt": r["finished_at"],
            }
            return result_obj

    def create_task_run(
        self,
        *,
        run_id: str,
        rule_id: str,
        rule_name: str,
        runtime_id: str,
        runtime_name: str,
        workflow_snapshot: dict[str, Any],
        queued_request: dict[str, Any] | None = None,
        trigger_source: str = "manual",
        schedule_id: str | None = None,
        schedule_name: str | None = None,
        proxy_mode: str = "inherit",
        proxy_id: str | None = None,
        proxy_name: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        is_code = is_code_flow_workflow(workflow_snapshot)
        total_steps = 0 if is_code else len([n for n in workflow_snapshot.get("nodes", []) if not n.get("disabled")])
        queued = queued_request is not None
        status = "queued" if queued else "running"
        persisted_request: dict[str, Any] | None = None
        if queued and isinstance(queued_request, dict):
            persisted_request = dict(queued_request)
            if isinstance(persisted_request.get("inputs"), dict):
                persisted_request["inputs"] = redact_inputs(
                    persisted_request["inputs"],
                    workflow_snapshot.get("inputs") if isinstance(workflow_snapshot, dict) else None,
                )
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            seq_row = conn.execute(f"SELECT coalesce(max(queue_seq), 0) AS mx FROM {tbl_tasks}").fetchone()
            next_seq = int(seq_row["mx"] or 0) + 1
            init_progress = (
                "等待运行"
                if queued
                else ("正在初始化代码流程" if is_code else f"0 / {total_steps} 步 · 正在启动浏览器")
            )
            conn.execute(
                f"""
                INSERT INTO {tbl_tasks} (
                    run_id, rule_id, rule_name, flow_kind, runtime_id, runtime_name, status,
                    progress_text, total_steps, completed_steps, total_rows, duration_ms,
                    error_message, workflow_snapshot_json, traces_json, datasets_json,
                    started_at, finished_at, execution_started_at, request_json,
                    trigger_source, schedule_id, schedule_name, queue_seq,
                    proxy_mode, proxy_id, proxy_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, NULL, ?, '[]', '{{}}', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    rule_id,
                    rule_name,
                    "code" if is_code else "graph",
                    runtime_id,
                    runtime_name,
                    status,
                    init_progress,
                    total_steps,
                    json.dumps(workflow_snapshot, ensure_ascii=False),
                    now,
                    None if queued else now,
                    json.dumps(persisted_request, ensure_ascii=False) if persisted_request is not None else None,
                    trigger_source or "manual",
                    schedule_id,
                    schedule_name,
                    next_seq,
                    proxy_mode or "inherit",
                    proxy_id,
                    proxy_name,
                ),
            )
            conn.execute(
                f"UPDATE {tbl_rules} SET last_run_id = ?, last_run_status = ?, last_run_rows = 0, last_run_at = ? WHERE id = ?",
                (run_id, status, now, rule_id),
            )
        self._notify_change("tasks", "created", run_id, {"ruleId": rule_id, "status": status})
        return self.get_task(run_id)

    def claim_next_task(self, limit: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            running = conn.execute(f"SELECT count(*) FROM {tbl_tasks} WHERE status IN ('running', 'pausing', 'paused')").fetchone()[0]
            if running >= limit:
                return None
            row = conn.execute(
                f"SELECT run_id, total_steps, request_json, workflow_snapshot_json FROM {tbl_tasks} WHERE status = 'queued' ORDER BY queue_seq LIMIT 1",
            ).fetchone()
            if row is None:
                return None
            run_id = row["run_id"]
            now = utc_now_iso()
            try:
                wf_raw = json.loads(row["workflow_snapshot_json"] or "{}")
            except Exception:
                wf_raw = {}
            is_code = is_code_flow_workflow(wf_raw)
            progress = "正在初始化代码流程" if is_code else f"0 / {int(row['total_steps'] or 0)} 步 · 正在启动浏览器"
            conn.execute(
                f"""UPDATE {tbl_tasks} SET status = 'running', execution_started_at = ?,
                   progress_text = ? WHERE run_id = ?""", (now, progress, run_id),
            )
            conn.execute(f"UPDATE {tbl_rules} SET last_run_status = 'running' WHERE last_run_id = ?", (run_id,))
        return self.get_task(run_id), json.loads(row["request_json"] or "{}")

    def cancel_queued_task(self, run_id: str) -> bool:
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            result = conn.execute(
                f"""UPDATE {tbl_tasks} SET status = 'stopped', progress_text = '已取消排队', finished_at = ?, request_json = NULL
                   WHERE run_id = ? AND status = 'queued'""", (utc_now_iso(), run_id),
            )
            if result.rowcount:
                conn.execute(f"UPDATE {tbl_rules} SET last_run_status = 'stopped' WHERE last_run_id = ?", (run_id,))
            return bool(result.rowcount)

    def task_status(self, run_id: str) -> str | None:
        tbl_tasks = self._db.t("task_runs")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT status FROM {tbl_tasks} WHERE run_id = ?", (run_id,)).fetchone()
            return row["status"] if row is not None else None

    def set_task_state(self, run_id: str, expected: tuple[str, ...], status: str) -> bool:
        placeholders = ", ".join("?" for _ in expected)
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            result = conn.execute(
                f"UPDATE {tbl_tasks} SET status = ? WHERE run_id = ? AND status IN ({placeholders})",
                (status, run_id, *expected),
            )
            if result.rowcount:
                conn.execute(f"UPDATE {tbl_rules} SET last_run_status = ? WHERE last_run_id = ?", (status, run_id))
            return bool(result.rowcount)

    def delete_task(self, run_id: str) -> bool:
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            row = conn.execute(f"SELECT rule_id, status FROM {tbl_tasks} WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if row["status"] not in ("completed", "failed", "stopped"):
                return False
            rule_id = row["rule_id"]
            conn.execute(f"DELETE FROM {tbl_tasks} WHERE run_id = ?", (run_id,))
            latest = conn.execute(
                f"SELECT run_id, status, total_rows, started_at FROM {tbl_tasks} WHERE rule_id = ? ORDER BY queue_seq DESC, started_at DESC LIMIT 1",
                (rule_id,),
            ).fetchone()
            last_run = tuple(latest) if latest is not None else (None, "idle", 0, None)
            conn.execute(
                f"UPDATE {tbl_rules} SET last_run_id = ?, last_run_status = ?, last_run_rows = ?, last_run_at = ? WHERE id = ? AND last_run_id = ?",
                (*last_run, rule_id, run_id),
            )
            return True

    def update_task_progress(
        self,
        run_id: str,
        *,
        completed_steps: int,
        total_steps: int,
        current_label: str,
        total_rows: int,
        traces: list[dict[str, Any]] | None = None,
        datasets: dict[str, list[Any]] | None = None,
    ) -> None:
        tbl_tasks = self._db.t("task_runs")
        effective_total = max(int(total_steps), int(completed_steps))
        completed_steps = min(int(completed_steps), effective_total) if effective_total > 0 else 0
        progress = f"{completed_steps} / {effective_total} 步 · {current_label}" if effective_total > 0 else current_label
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                f"""
                UPDATE {tbl_tasks}
                SET completed_steps = ?, total_steps = CASE WHEN ? > 0 THEN ? ELSE total_steps END,
                    progress_text = ?, total_rows = ?,
                    traces_json = coalesce(?, traces_json), datasets_json = coalesce(?, datasets_json)
                WHERE run_id = ? AND status IN ('running', 'pausing', 'paused')
                """,
                (completed_steps, effective_total, effective_total, progress, total_rows,
                 json.dumps(traces, ensure_ascii=False, default=str) if traces is not None else None,
                 json.dumps(datasets, ensure_ascii=False, default=str) if datasets is not None else None, run_id),
            )

    def finalize_task_run(
        self,
        run_id: str,
        *,
        rule_id: str,
        status: str,
        duration_ms: float,
        traces: list[dict[str, Any]],
        datasets: dict[str, list[Any]],
        error_message: str | None = None,
        total_rows: int | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        sample_rows = sum(len(rows) for rows in datasets.values() if isinstance(rows, list))
        effective_total_rows = int(total_rows) if total_rows is not None else sample_rows
        completed_steps = len({
            t.get("nodeId") or t.get("id") or t.get("name")
            for t in traces
            if isinstance(t, dict) and t.get("status") in ("success", "completed")
        })
        failed_step = next(
            (t for t in traces if isinstance(t, dict) and t.get("status") in ("error", "failed")),
            None,
        )
        tbl_tasks = self._db.t("task_runs")
        tbl_rules = self._db.t("rules")
        diag_json = json.dumps(diagnostics, ensure_ascii=False, default=str) if diagnostics is not None else None
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(f"SELECT total_steps FROM {tbl_tasks} WHERE run_id = ?", (run_id,)).fetchone()
            stored_total = int(cur["total_steps"] or 0) if cur else 0
            total_steps = max(stored_total, len(traces)) if stored_total == 0 else max(stored_total, completed_steps)
            completed_steps = min(completed_steps, total_steps) if total_steps > 0 else completed_steps
            if status == "completed":
                progress = f"{completed_steps} / {total_steps} 步 · 执行完成"
            elif status == "stopped":
                progress = f"{completed_steps} / {total_steps} 步 · 已手动停止"
            else:
                fail_label = (failed_step.get("label") or failed_step.get("name")) if failed_step else "执行异常"
                progress = f"{completed_steps} / {total_steps} 步 · {fail_label} 失败"

            finished = conn.execute(
                f"""
                UPDATE {tbl_tasks}
                SET status = ?, progress_text = ?, completed_steps = ?, total_steps = ?,
                    total_rows = ?, duration_ms = ?, error_message = ?,
                    traces_json = ?, datasets_json = ?,
                    diagnostics_json = coalesce(?, diagnostics_json),
                    finished_at = ?, request_json = NULL
                WHERE run_id = ? AND status IN ('running', 'pausing', 'paused')
                """,
                (
                    status,
                    progress,
                    completed_steps,
                    total_steps,
                    effective_total_rows,
                    round(duration_ms, 1),
                    error_message,
                    json.dumps(traces, ensure_ascii=False, default=str),
                    json.dumps(datasets, ensure_ascii=False, default=str),
                    diag_json,
                    now,
                    run_id,
                ),
            )
            if finished.rowcount:
                conn.execute(
                    f"UPDATE {tbl_rules} SET last_run_status = ?, last_run_rows = ? WHERE id = ? AND last_run_id = ?",
                    (status, effective_total_rows, rule_id, run_id),
                )
        self._notify_change("tasks", "finalized", run_id, {"ruleId": rule_id, "status": status, "totalRows": effective_total_rows})
        return self.get_task(run_id)

    @staticmethod
    def _agent_row_to_summary(row: Any) -> dict[str, Any]:
        return {
            "id": str(row[0]),
            "ruleId": str(row[1]),
            "title": str(row[2]),
            "messageCount": int(row[3] or 0),
            "lastStatus": str(row[4] or "idle"),
            "preview": str(row[5] or ""),
            "createdAt": str(row[6]),
            "updatedAt": str(row[7]),
        }

    def list_agent_threads(self, rule_id: str) -> list[dict[str, Any]]:
        tbl = self._db.t("agent_conversations")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT id, rule_id, title, message_count, last_status, preview, created_at, updated_at
                FROM {tbl}
                WHERE rule_id = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (rule_id,),
            ).fetchall()
        return [self._agent_row_to_summary(row) for row in rows]

    def get_agent_thread(self, rule_id: str, thread_id: str) -> dict[str, Any] | None:
        import json as _json

        tbl = self._db.t("agent_conversations")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT id, rule_id, title, message_count, last_status, preview, created_at, updated_at, messages_json
                FROM {tbl}
                WHERE rule_id = ? AND id = ?
                """,
                (rule_id, thread_id),
            ).fetchone()
        if row is None:
            return None
        record = self._agent_row_to_summary(row)
        try:
            parsed = _json.loads(row[8])
            record["messages"] = parsed if isinstance(parsed, list) else []
        except Exception:
            record["messages"] = []
        return record

    def save_agent_thread(
        self,
        rule_id: str,
        thread_id: str,
        *,
        title: str,
        messages: list[dict[str, Any]],
        last_status: str = "idle",
        preview: str = "",
    ) -> dict[str, Any]:
        from datetime import datetime, timezone
        import json as _json

        now = datetime.now(timezone.utc).isoformat()
        safe_messages = [item for item in messages if isinstance(item, dict)]
        clean_title = (title or "").strip()[:120] or "新对话"
        clean_status = last_status if last_status in {"idle", "running", "done", "error"} else "idle"
        clean_preview = (preview or "").strip()[:240]
        messages_json = _json.dumps(safe_messages, ensure_ascii=False)
        msg_count = len(safe_messages)
        tbl = self._db.t("agent_conversations")
        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                f"SELECT created_at FROM {tbl} WHERE rule_id = ? AND id = ?",
                (rule_id, thread_id),
            ).fetchone()
            created_at = str(existing[0]) if existing else now
            self._db.upsert(
                conn,
                "agent_conversations",
                ("rule_id", "id"),
                {
                    "id": thread_id,
                    "rule_id": rule_id,
                    "title": clean_title,
                    "messages_json": messages_json,
                    "message_count": msg_count,
                    "last_status": clean_status,
                    "preview": clean_preview,
                    "created_at": created_at,
                    "updated_at": now,
                },
                update_cols=("title", "messages_json", "message_count", "last_status", "preview", "updated_at"),
            )
        return {
            "id": thread_id,
            "ruleId": rule_id,
            "title": clean_title,
            "messageCount": msg_count,
            "lastStatus": clean_status,
            "preview": clean_preview,
            "createdAt": created_at,
            "updatedAt": now,
            "messages": safe_messages,
        }

    def delete_agent_thread(self, rule_id: str, thread_id: str) -> bool:
        tbl = self._db.t("agent_conversations")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"DELETE FROM {tbl} WHERE rule_id = ? AND id = ?",
                (rule_id, thread_id),
            )
            return cur.rowcount > 0

    def _schedule_select(self) -> str:
        t_jobs = self._db.t("scheduled_jobs")
        t_rules = self._db.t("rules")
        t_rt = self._db.t("runtime_profiles")
        t_runs = self._db.t("task_runs")
        t_px = self._db.t("proxy_profiles")
        return f"""
            SELECT s.*,
                   r.name AS rule_name,
                   r.target_domain AS target_domain,
                   rt.name AS runtime_name,
                   px.name AS proxy_profile_name,
                   tr.status AS last_run_status,
                   tr.total_rows AS last_run_rows,
                   tr.duration_ms AS last_run_duration_ms
            FROM {t_jobs} AS s
            LEFT JOIN {t_rules} AS r ON r.id = s.rule_id
            LEFT JOIN {t_rt} AS rt ON rt.id = s.runtime_id
            LEFT JOIN {t_px} AS px ON px.id = s.proxy_id
            LEFT JOIN {t_runs} AS tr ON tr.run_id = s.last_run_id
        """

    @staticmethod
    def _row_to_schedule(row: Any, *, include_secrets: bool = False) -> dict[str, Any]:
        try:
            config = json.loads(row["config_json"] or "{}")
            if not isinstance(config, dict):
                config = {}
        except Exception:
            config = {}
        try:
            inputs = json.loads(row["inputs_json"] or "{}")
            if not isinstance(inputs, dict):
                inputs = {}
        except Exception:
            inputs = {}
        if not include_secrets:
            inputs = redact_inputs(inputs)
        proxy_mode = str(row["proxy_mode"] or "inherit")
        proxy_id = row["proxy_id"]
        if proxy_mode == "default":
            proxy_name: str | None = "使用默认代理"
        elif proxy_mode == "profile":
            proxy_name = row["proxy_profile_name"] or "已删除代理"
        elif proxy_mode == "direct":
            proxy_name = "强制直连"
        else:
            proxy_name = None
        try:
            raw_ikey = row["idempotency_key"]
        except (KeyError, IndexError, TypeError):
            raw_ikey = None
        return {
            "id": row["id"],
            "name": row["name"],
            "ruleId": row["rule_id"],
            "ruleName": row["rule_name"] or "已删除流程",
            "targetDomain": row["target_domain"] or "",
            "enabled": bool(row["enabled"]),
            "status": row["status"],
            "mode": row["mode"],
            "config": config,
            "summary": row["summary_text"] or "",
            "timezone": row["timezone"] or "local",
            "runtimeId": row["runtime_id"],
            "runtimeName": row["runtime_name"] if row["runtime_id"] else None,
            "proxyMode": proxy_mode,
            "proxyId": proxy_id,
            "proxyName": proxy_name,
            "inputs": inputs,
            "headless": None if row["headless"] is None else bool(row["headless"]),
            "overlapPolicy": row["overlap_policy"] or "skip",
            "misfirePolicy": row["misfire_policy"] or "skip",
            "misfireGraceSec": int(row["misfire_grace_sec"] if row["misfire_grace_sec"] is not None else 1800),
            "nextRunAt": row["next_run_at"],
            "lastTriggeredAt": row["last_triggered_at"],
            "lastTriggerStatus": row["last_trigger_status"],
            "lastRunId": row["last_run_id"],
            "lastRunStatus": row["last_run_status"],
            "lastRunRows": row["last_run_rows"],
            "lastRunDurationMs": row["last_run_duration_ms"],
            "lastError": row["last_error"],
            "runCount": int(row["run_count"] or 0),
            "skipCount": int(row["skip_count"] or 0),
            "createdBy": row["created_by"] or "user",
            "idempotencyKey": raw_ikey or None,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_schedules(
        self,
        *,
        rule_id: str | None = None,
        status: str | None = None,
        query: str = "",
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        q = query.strip()
        criteria: list[str] = []
        params: list[Any] = []
        if rule_id:
            criteria.append("s.rule_id = ?")
            params.append(rule_id)
        if status and status != "all":
            criteria.append("s.status = ?")
            params.append(status)
        if q:
            like_q = self._db.escape_like(q)
            rname_expr = self._db.like_expr("coalesce(r.name, '')")
            sum_expr = self._db.like_expr("coalesce(s.summary_text, '')")
            criteria.append(
                f"({self._db.like_expr('s.name')} OR {rname_expr} "
                f"OR {sum_expr} OR {self._db.like_expr('s.id')})"
            )
            params.extend((like_q, like_q, like_q, like_q))
        where = f"WHERE {' AND '.join(criteria)}" if criteria else ""
        t_jobs = self._db.t("scheduled_jobs")
        with self._lock, closing(self._connect()) as conn:
            stats_row = conn.execute(
                f"""
                SELECT count(*) AS total,
                       coalesce(sum(case when enabled = 1 and status = 'active' then 1 else 0 end), 0) AS active_count,
                       coalesce(sum(case when status = 'paused' then 1 else 0 end), 0) AS paused_count,
                       coalesce(sum(case when status = 'completed' then 1 else 0 end), 0) AS completed_count,
                       coalesce(sum(case when status = 'missed' then 1 else 0 end), 0) AS missed_count,
                       coalesce(sum(run_count), 0) AS total_runs
                FROM {t_jobs}
                """
            ).fetchone()
            next_row = conn.execute(
                f"""
                SELECT next_run_at
                FROM {t_jobs}
                WHERE enabled = 1 AND status = 'active' AND next_run_at IS NOT NULL
                ORDER BY next_run_at ASC
                LIMIT 1
                """
            ).fetchone()
            rows = conn.execute(
                f"""
                {self._schedule_select()}
                {where}
                ORDER BY CASE WHEN s.enabled = 1 AND s.status = 'active' THEN 0 ELSE 1 END,
                         CASE WHEN s.next_run_at IS NULL THEN 1 ELSE 0 END,
                         s.next_run_at ASC,
                         s.updated_at DESC
                """,
                params,
            ).fetchall()
        stats = {
            "total": int(stats_row["total"] or 0),
            "active": int(stats_row["active_count"] or 0),
            "paused": int(stats_row["paused_count"] or 0),
            "completed": int(stats_row["completed_count"] or 0),
            "missed": int(stats_row["missed_count"] or 0),
            "totalRuns": int(stats_row["total_runs"] or 0),
            "nextRunAt": next_row["next_run_at"] if next_row else None,
        }
        return {"schedules": [self._row_to_schedule(r, include_secrets=include_secrets) for r in rows], "stats": stats}

    def get_schedule(self, schedule_id: str, *, include_secrets: bool = False) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"{self._schedule_select()} WHERE s.id = ?", (schedule_id,)).fetchone()
            if row is None:
                raise KeyError(f"Schedule '{schedule_id}' not found.")
            return self._row_to_schedule(row, include_secrets=include_secrets)

    def get_schedule_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        include_secrets: bool = False,
    ) -> dict[str, Any] | None:
        clean = str(idempotency_key or "").strip()[:191]
        if not clean:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"{self._schedule_select()} WHERE s.idempotency_key = ?", (clean,)).fetchone()
            return self._row_to_schedule(row, include_secrets=include_secrets) if row is not None else None

    def create_schedule(
        self,
        *,
        name: str,
        rule_id: str,
        enabled: bool,
        status: str,
        mode: str,
        config: dict[str, Any],
        summary: str,
        timezone_name: str = "local",
        runtime_id: str | None = None,
        inputs: dict[str, Any] | None = None,
        headless: bool | None = None,
        overlap_policy: str = "skip",
        misfire_policy: str = "skip",
        misfire_grace_sec: int = 1800,
        next_run_at: str | None = None,
        created_by: str = "user",
        proxy_mode: str = "inherit",
        proxy_id: str | None = None,
        schedule_id: str | None = None,
        created_at: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        sid = schedule_id or f"sch_{uuid.uuid4().hex[:12]}"
        now = created_at or utc_now_iso()
        clean_ikey = str(idempotency_key or "").strip()[:191] or None
        t_jobs = self._db.t("scheduled_jobs")
        deduplicated = False
        existing_id: str | None = None
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.begin_immediate()
                if clean_ikey is not None:
                    existing = conn.execute(
                        f"SELECT id FROM {t_jobs} WHERE idempotency_key = ?",
                        (clean_ikey,),
                    ).fetchone()
                    if existing is not None:
                        existing_id = str(existing["id"])
                        deduplicated = True
                if not deduplicated:
                    conn.execute(
                        f"""
                        INSERT INTO {t_jobs} (
                            id, name, rule_id, enabled, status, mode, config_json, summary_text,
                            timezone, runtime_id, inputs_json, headless, overlap_policy, misfire_policy,
                            misfire_grace_sec, next_run_at, last_triggered_at, last_trigger_status,
                            last_run_id, last_error, run_count, skip_count, created_by, proxy_mode, proxy_id,
                            idempotency_key, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 0, 0, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            name,
                            rule_id,
                            1 if enabled else 0,
                            status,
                            mode,
                            json.dumps(config, ensure_ascii=False),
                            summary,
                            timezone_name,
                            runtime_id,
                            json.dumps(inputs or {}, ensure_ascii=False),
                            None if headless is None else (1 if headless else 0),
                            overlap_policy,
                            misfire_policy,
                            int(misfire_grace_sec),
                            next_run_at,
                            created_by,
                            proxy_mode or "inherit",
                            proxy_id,
                            clean_ikey,
                            now,
                            now,
                        ),
                    )
        except sqlite3.IntegrityError:
            if clean_ikey is not None:
                found = self.get_schedule_by_idempotency_key(clean_ikey)
                if found is not None:
                    return {**found, "deduplicated": True}
            raise
        if deduplicated and existing_id is not None:
            return {**self.get_schedule(existing_id), "deduplicated": True}
        return {**self.get_schedule(sid), "deduplicated": False}

    def update_schedule(
        self,
        schedule_id: str,
        *,
        name: str,
        rule_id: str,
        enabled: bool,
        status: str,
        mode: str,
        config: dict[str, Any],
        summary: str,
        timezone_name: str = "local",
        runtime_id: str | None = None,
        inputs: dict[str, Any] | None = None,
        headless: bool | None = None,
        overlap_policy: str = "skip",
        misfire_policy: str = "skip",
        misfire_grace_sec: int = 1800,
        next_run_at: str | None = None,
        proxy_mode: str = "inherit",
        proxy_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        t_jobs = self._db.t("scheduled_jobs")
        t_alerts = self._db.t("missed_schedule_alerts")
        with self._lock, closing(self._connect()) as conn, conn:
            existing_row = conn.execute(
                f"SELECT inputs_json FROM {t_jobs} WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            if existing_row is None:
                raise KeyError(f"Schedule '{schedule_id}' not found.")
            try:
                prev_inputs = json.loads(existing_row["inputs_json"] or "{}")
                if not isinstance(prev_inputs, dict):
                    prev_inputs = {}
            except Exception:
                prev_inputs = {}
            merged_inputs = dict(inputs or {})
            for k, v in list(merged_inputs.items()):
                if is_sensitive_key(str(k)) and is_masked_placeholder(v) and k in prev_inputs:
                    merged_inputs[k] = prev_inputs[k]
            cur = conn.execute(
                f"""
                UPDATE {t_jobs}
                SET name = ?, rule_id = ?, enabled = ?, status = ?, mode = ?, config_json = ?,
                    summary_text = ?, timezone = ?, runtime_id = ?, inputs_json = ?, headless = ?,
                    overlap_policy = ?, misfire_policy = ?, misfire_grace_sec = ?,
                    next_run_at = ?, proxy_mode = ?, proxy_id = ?, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    rule_id,
                    1 if enabled else 0,
                    status,
                    mode,
                    json.dumps(config, ensure_ascii=False),
                    summary,
                    timezone_name,
                    runtime_id,
                    json.dumps(merged_inputs, ensure_ascii=False),
                    None if headless is None else (1 if headless else 0),
                    overlap_policy,
                    misfire_policy,
                    int(misfire_grace_sec),
                    next_run_at,
                    proxy_mode or "inherit",
                    proxy_id,
                    now,
                    schedule_id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Schedule '{schedule_id}' not found.")
            conn.execute(f"DELETE FROM {t_alerts} WHERE schedule_id = ?", (schedule_id,))
        return self.get_schedule(schedule_id)

    def update_schedule_inputs_raw(self, schedule_id: str, inputs: dict[str, Any]) -> None:
        """Internal helper for maintenance/migration scripts to update raw scheduled_jobs.inputs_json."""
        t_jobs = self._db.t("scheduled_jobs")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"UPDATE {t_jobs} SET inputs_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(inputs or {}, ensure_ascii=False), utc_now_iso(), schedule_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Schedule '{schedule_id}' not found.")

    def set_schedule_enabled(
        self,
        schedule_id: str,
        enabled: bool,
        *,
        status: str,
        next_run_at: str | None,
    ) -> dict[str, Any]:
        t_jobs = self._db.t("scheduled_jobs")
        t_alerts = self._db.t("missed_schedule_alerts")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"""
                UPDATE {t_jobs}
                SET enabled = ?, status = ?, next_run_at = ?, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (1 if enabled else 0, status, next_run_at, utc_now_iso(), schedule_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Schedule '{schedule_id}' not found.")
            conn.execute(f"DELETE FROM {t_alerts} WHERE schedule_id = ?", (schedule_id,))
        return self.get_schedule(schedule_id)

    def delete_schedule(self, schedule_id: str) -> bool:
        t_jobs = self._db.t("scheduled_jobs")
        t_alerts = self._db.t("missed_schedule_alerts")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(f"DELETE FROM {t_alerts} WHERE schedule_id = ?", (schedule_id,))
            cur = conn.execute(f"DELETE FROM {t_jobs} WHERE id = ?", (schedule_id,))
            return cur.rowcount > 0

    def list_due_schedules(self, now_iso: str, *, include_secrets: bool = True) -> list[dict[str, Any]]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                {self._schedule_select()}
                WHERE s.enabled = 1 AND s.status = 'active'
                  AND s.next_run_at IS NOT NULL AND s.next_run_at <= ?
                ORDER BY s.next_run_at ASC
                """,
                (now_iso,),
            ).fetchall()
            return [self._row_to_schedule(r, include_secrets=include_secrets) for r in rows]

    def get_earliest_next_run_at(self) -> str | None:
        t_jobs = self._db.t("scheduled_jobs")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"""
                SELECT next_run_at FROM {t_jobs}
                WHERE enabled = 1 AND status = 'active' AND next_run_at IS NOT NULL
                ORDER BY next_run_at ASC LIMIT 1
                """
            ).fetchone()
            return str(row["next_run_at"]) if row and row["next_run_at"] else None

    def has_active_run_for_schedule(self, schedule_id: str) -> bool:
        t_runs = self._db.t("task_runs")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT 1 FROM {t_runs} WHERE schedule_id = ? AND status IN ('queued', 'running', 'pausing', 'paused') LIMIT 1",
                (schedule_id,),
            ).fetchone()
            return row is not None

    def record_schedule_dispatch(
        self,
        schedule_id: str,
        *,
        run_id: str,
        triggered_at: str,
        next_run_at: str | None,
        status: str,
        enabled: bool,
        update_next: bool = True,
    ) -> dict[str, Any]:
        t_jobs = self._db.t("scheduled_jobs")
        t_alerts = self._db.t("missed_schedule_alerts")
        with self._lock, closing(self._connect()) as conn, conn:
            if update_next:
                conn.execute(
                    f"""
                    UPDATE {t_jobs}
                    SET last_triggered_at = ?, last_trigger_status = 'dispatched', last_run_id = ?,
                        last_error = NULL, run_count = run_count + 1,
                        next_run_at = ?, status = ?, enabled = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (triggered_at, run_id, next_run_at, status, 1 if enabled else 0, utc_now_iso(), schedule_id),
                )
            else:
                conn.execute(
                    f"""
                    UPDATE {t_jobs}
                    SET last_triggered_at = ?, last_trigger_status = 'dispatched', last_run_id = ?,
                        last_error = NULL, run_count = run_count + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (triggered_at, run_id, utc_now_iso(), schedule_id),
                )
            conn.execute(f"DELETE FROM {t_alerts} WHERE schedule_id = ?", (schedule_id,))
        return self.get_schedule(schedule_id)

    def record_schedule_skip(
        self,
        schedule_id: str,
        *,
        trigger_status: str,
        triggered_at: str,
        next_run_at: str | None,
        status: str,
        enabled: bool,
        error: str | None = None,
    ) -> dict[str, Any]:
        t_jobs = self._db.t("scheduled_jobs")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                f"""
                UPDATE {t_jobs}
                SET last_triggered_at = ?, last_trigger_status = ?, last_error = ?,
                    skip_count = skip_count + CASE WHEN ? = 'skipped_overlap' THEN 1 ELSE 0 END,
                    next_run_at = ?, status = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    triggered_at,
                    trigger_status,
                    error,
                    trigger_status,
                    next_run_at,
                    status,
                    1 if enabled else 0,
                    utc_now_iso(),
                    schedule_id,
                ),
            )
        return self.get_schedule(schedule_id)

    def update_schedule_next_run(
        self,
        schedule_id: str,
        *,
        next_run_at: str | None,
        status: str,
        enabled: bool,
        last_trigger_status: str | None = None,
        last_error: str | None = None,
    ) -> None:
        t_jobs = self._db.t("scheduled_jobs")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                f"""
                UPDATE {t_jobs}
                SET next_run_at = ?, status = ?, enabled = ?,
                    last_trigger_status = coalesce(?, last_trigger_status),
                    last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_run_at, status, 1 if enabled else 0, last_trigger_status, last_error, utc_now_iso(), schedule_id),
            )

    def upsert_missed_alert(
        self,
        *,
        schedule_id: str,
        schedule_name: str,
        rule_id: str,
        rule_name: str,
        mode: str,
        scheduled_at: str,
        missed_count: int = 1,
        reason: str = "startup",
    ) -> None:
        t_alerts = self._db.t("missed_schedule_alerts")
        clean_count = max(1, int(missed_count))
        now = utc_now_iso()
        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                f"SELECT scheduled_at, missed_count FROM {t_alerts} WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            if existing is not None:
                if existing["scheduled_at"] == scheduled_at:
                    final_count = max(int(existing["missed_count"] or 0), clean_count)
                else:
                    final_count = int(existing["missed_count"] or 0) + clean_count
            else:
                final_count = clean_count
            self._db.upsert(
                conn,
                "missed_schedule_alerts",
                ("schedule_id",),
                {
                    "schedule_id": schedule_id,
                    "schedule_name": schedule_name,
                    "rule_id": rule_id,
                    "rule_name": rule_name,
                    "mode": mode,
                    "scheduled_at": scheduled_at,
                    "missed_count": final_count,
                    "reason": reason,
                    "detected_at": now,
                },
            )

    def list_missed_alerts(self) -> list[dict[str, Any]]:
        t_alerts = self._db.t("missed_schedule_alerts")
        t_jobs = self._db.t("scheduled_jobs")
        t_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT m.schedule_id, s.name AS schedule_name, m.rule_id,
                       coalesce(r.name, m.rule_name) AS rule_name,
                       m.mode, m.scheduled_at, m.missed_count, m.reason, m.detected_at
                FROM {t_alerts} m
                INNER JOIN {t_jobs} s ON s.id = m.schedule_id
                LEFT JOIN {t_rules} r ON r.id = m.rule_id
                ORDER BY m.scheduled_at DESC
                """
            ).fetchall()
        return [
            {
                "scheduleId": row["schedule_id"],
                "scheduleName": row["schedule_name"],
                "ruleId": row["rule_id"],
                "ruleName": row["rule_name"],
                "mode": row["mode"],
                "scheduledAt": row["scheduled_at"],
                "missedCount": int(row["missed_count"] or 1),
                "reason": row["reason"] or "startup",
                "detectedAt": row["detected_at"],
            }
            for row in rows
        ]

    def dismiss_missed_alerts(self, schedule_ids: list[str] | None = None) -> int:
        t_alerts = self._db.t("missed_schedule_alerts")
        with self._lock, closing(self._connect()) as conn, conn:
            if schedule_ids is None:
                cur = conn.execute(f"DELETE FROM {t_alerts}")
                return int(cur.rowcount or 0)
            cleaned = [sid for sid in schedule_ids if isinstance(sid, str) and sid.strip()]
            if not cleaned:
                return 0
            placeholders = ", ".join("?" for _ in cleaned)
            cur = conn.execute(
                f"DELETE FROM {t_alerts} WHERE schedule_id IN ({placeholders})",
                cleaned,
            )
            return int(cur.rowcount or 0)

    # ── Output Target Profiles (Unified Connector Management) ────────────────

    @staticmethod
    def _normalize_output_target_config(
        kind: str,
        raw: dict[str, Any] | None,
        *,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if kind not in VALID_OUTPUT_TARGET_KINDS:
            raise ValueError(f"不支持的输出目标类型：{kind}")
        src = dict(raw or {})
        prev = dict(existing or {})
        for field in OUTPUT_TARGET_SECRET_FIELDS.get(kind, ()):
            clear_flag = f"clear{field[0].upper()}{field[1:]}"
            if src.pop(clear_flag, False):
                src[field] = ""
            elif field in src and src[field] not in (None, ""):
                src[field] = str(src[field])
            else:
                src[field] = str(prev.get(field) or "")

        if kind == "kafka":
            raw_servers = src.get("bootstrapServers") or ""
            if isinstance(raw_servers, list):
                servers = ",".join(str(x).strip() for x in raw_servers if str(x).strip())
            else:
                servers = str(raw_servers).strip()
            if not servers:
                raise ValueError("Kafka Bootstrap Servers 不能为空（例如 127.0.0.1:9092）。")
            return {
                "bootstrapServers": servers,
                "topic": str(src.get("topic") or "").strip(),
                "acks": str(src.get("acks") or "all").strip() or "all",
                "compressionType": str(src.get("compressionType") or "none").strip() or "none",
                "securityProtocol": str(src.get("securityProtocol") or "PLAINTEXT").strip() or "PLAINTEXT",
                "saslMechanism": str(src.get("saslMechanism") or "PLAIN").strip() or "PLAIN",
                "saslUsername": str(src.get("saslUsername") or "").strip(),
                "saslPassword": str(src.get("saslPassword") or ""),
            }

        if kind == "rabbitmq":
            url = str(src.get("url") or "").strip()
            host = str(src.get("host") or "").strip()
            if not url and not host:
                raise ValueError("RabbitMQ 请填写 AMQP URL 或主机地址。")
            try:
                port = int(src.get("port") or 5672)
            except (TypeError, ValueError) as exc:
                raise ValueError("RabbitMQ 端口必须为整数。") from exc
            return {
                "url": url,
                "host": host or "127.0.0.1",
                "port": port,
                "virtualHost": str(src.get("virtualHost") or "/").strip() or "/",
                "username": str(src.get("username") or "guest").strip(),
                "password": str(src.get("password") or ""),
                "ssl": bool(src.get("ssl", False)),
                "exchange": str(src.get("exchange") or "").strip(),
                "routingKey": str(src.get("routingKey") or "").strip(),
                "queue": str(src.get("queue") or "").strip(),
                "persistent": bool(src.get("persistent", True)),
            }

        if kind == "redis_stream":
            host = str(src.get("host") or "").strip()
            if not host:
                raise ValueError("Redis Stream 主机地址不能为空。")
            try:
                port = int(src.get("port") or 6379)
                db = int(src.get("db") or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError("Redis 端口与 DB 索引必须为整数。") from exc
            raw_max_len = src.get("maxLen")
            max_len: int | None = None
            if raw_max_len not in (None, "", 0, "0"):
                try:
                    max_len = max(1, int(raw_max_len))
                except (TypeError, ValueError) as exc:
                    raise ValueError("Redis Stream maxLen 必须为正整数。") from exc
            return {
                "host": host,
                "port": port,
                "db": db,
                "username": str(src.get("username") or "").strip(),
                "password": str(src.get("password") or ""),
                "ssl": bool(src.get("ssl", False)),
                "streamKey": str(src.get("streamKey") or "").strip(),
                "maxLen": max_len,
            }

        # webhook
        url = str(src.get("url") or "").strip()
        if not url or not url.startswith(("http://", "https://")):
            raise ValueError("Webhook URL 必须以 http:// 或 https:// 开头。")
        headers = src.get("headers") if isinstance(src.get("headers"), dict) else {}
        clean_headers = {str(k).strip(): str(v) for k, v in headers.items() if str(k).strip()}
        try:
            timeout_sec = max(1, min(120, int(src.get("timeoutSec") or 15)))
        except (TypeError, ValueError):
            timeout_sec = 15
        return {
            "url": url,
            "method": "PUT" if str(src.get("method") or "POST").upper() == "PUT" else "POST",
            "headers": clean_headers,
            "authType": str(src.get("authType") or "none").strip() or "none",
            "authHeaderName": str(src.get("authHeaderName") or "X-API-Key").strip() or "X-API-Key",
            "authToken": str(src.get("authToken") or ""),
            "timeoutSec": timeout_sec,
        }

    @staticmethod
    def _mask_output_target_config(kind: str, config: dict[str, Any]) -> dict[str, Any]:
        masked = deepcopy(config)
        for field in OUTPUT_TARGET_SECRET_FIELDS.get(kind, ()):
            secret_val = str(masked.pop(field, "") or "")
            cap = f"{field[0].upper()}{field[1:]}"
            masked[f"has{cap}"] = bool(secret_val)
            masked[f"{field}Masked"] = "••••••" if secret_val else ""
            masked[field] = ""
        return masked

    @classmethod
    def _summarize_output_target(cls, kind: str, config: dict[str, Any]) -> str:
        return sanitize_output_target_summary(kind, config)

    @classmethod
    def _row_to_output_target(cls, row: Any, *, include_secrets: bool = False) -> dict[str, Any]:
        kind = str(row["kind"])
        try:
            cfg = json.loads(row["config_json"] or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception:
            cfg = {}
        exposed_cfg = deepcopy(cfg) if include_secrets else cls._mask_output_target_config(kind, cfg)
        return {
            "id": row["id"],
            "name": row["name"],
            "kind": kind,
            "config": exposed_cfg,
            "summary": cls._summarize_output_target(kind, cfg),
            "isDefault": bool(row["is_default"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_output_targets(
        self,
        *,
        kind: str | None = None,
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        t_targets = self._db.t("output_target_profiles")
        criteria: list[str] = []
        params: list[Any] = []
        if kind and kind != "all":
            criteria.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(criteria)}" if criteria else ""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM {t_targets} {where} ORDER BY kind ASC, is_default DESC, updated_at DESC",
                params,
            ).fetchall()
        return [self._row_to_output_target(r, include_secrets=include_secrets) for r in rows]

    def get_output_target(self, target_id: str, *, include_secrets: bool = False) -> dict[str, Any]:
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT * FROM {t_targets} WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise KeyError(f"Output target '{target_id}' not found.")
        return self._row_to_output_target(row, include_secrets=include_secrets)

    def resolve_output_target(self, target_id: str | None, kind: str) -> dict[str, Any] | None:
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn:
            row = None
            if target_id:
                row = conn.execute(
                    f"SELECT * FROM {t_targets} WHERE id = ? AND kind = ?",
                    (target_id, kind),
                ).fetchone()
            if row is None and not target_id:
                row = conn.execute(
                    f"SELECT * FROM {t_targets} WHERE kind = ? ORDER BY is_default DESC, created_at ASC LIMIT 1",
                    (kind,),
                ).fetchone()
        return self._row_to_output_target(row, include_secrets=True) if row is not None else None

    def configured_output_target_kinds(self) -> list[str]:
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT DISTINCT kind FROM {t_targets}").fetchall()
        return [str(r["kind"]) for r in rows if r["kind"] in VALID_OUTPUT_TARGET_KINDS]

    def create_output_target(
        self,
        *,
        name: str,
        kind: str,
        config: dict[str, Any],
        is_default: bool = False,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("连接器名称不能为空。")
        normalized_cfg = self._normalize_output_target_config(kind, config)
        tid = f"otgt_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            has_existing = conn.execute(
                f"SELECT 1 FROM {t_targets} WHERE kind = ? LIMIT 1",
                (kind,),
            ).fetchone()
            effective_default = bool(is_default or has_existing is None)
            if effective_default:
                conn.execute(f"UPDATE {t_targets} SET is_default = 0 WHERE kind = ?", (kind,))
            self._db.upsert(
                conn,
                "output_target_profiles",
                ("id",),
                {
                    "id": tid,
                    "name": clean_name[:240],
                    "kind": kind,
                    "config_json": json.dumps(normalized_cfg, ensure_ascii=False),
                    "is_default": 1 if effective_default else 0,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        return self.get_output_target(tid)

    def update_output_target(
        self,
        target_id: str,
        *,
        name: str | None = None,
        config: dict[str, Any] | None = None,
        is_default: bool | None = None,
    ) -> dict[str, Any]:
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT * FROM {t_targets} WHERE id = ?", (target_id,)).fetchone()
            if row is None:
                raise KeyError(f"Output target '{target_id}' not found.")
            kind = str(row["kind"])
            existing_cfg = json.loads(row["config_json"] or "{}")
            clean_name = row["name"] if name is None else name.strip()
            if not clean_name:
                raise ValueError("连接器名称不能为空。")
            next_cfg = (
                existing_cfg
                if config is None
                else self._normalize_output_target_config(kind, config, existing=existing_cfg)
            )
            next_default = bool(row["is_default"]) if is_default is None else bool(is_default)
            if next_default:
                conn.execute(f"UPDATE {t_targets} SET is_default = 0 WHERE kind = ? AND id != ?", (kind, target_id))
            self._db.upsert(
                conn,
                "output_target_profiles",
                ("id",),
                {
                    "id": target_id,
                    "name": clean_name[:240],
                    "kind": kind,
                    "config_json": json.dumps(next_cfg, ensure_ascii=False),
                    "is_default": 1 if next_default else 0,
                    "created_at": row["created_at"],
                    "updated_at": utc_now_iso(),
                },
                update_cols=("name", "config_json", "is_default", "updated_at"),
            )
        return self.get_output_target(target_id)

    def delete_output_target(self, target_id: str) -> bool:
        t_targets = self._db.t("output_target_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT kind, is_default FROM {t_targets} WHERE id = ?", (target_id,)).fetchone()
            if row is None:
                return False
            cur = conn.execute(f"DELETE FROM {t_targets} WHERE id = ?", (target_id,))
            if bool(row["is_default"]):
                replacement = conn.execute(
                    f"SELECT id FROM {t_targets} WHERE kind = ? ORDER BY created_at ASC LIMIT 1",
                    (row["kind"],),
                ).fetchone()
                if replacement is not None:
                    conn.execute(f"UPDATE {t_targets} SET is_default = 1 WHERE id = ?", (replacement["id"],))
            return int(cur.rowcount or 0) > 0

    # ── Proxy Network Profiles ────────────────────────────────────────────────

    @staticmethod
    def _parse_proxy_test_json(raw: Any) -> dict[str, Any] | None:
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) and parsed else None
        except Exception:
            return None

    @staticmethod
    def _parse_json_dict(raw: Any) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _merge_encrypted_provider_secrets(
        self,
        existing_encrypted: dict[str, Any] | None,
        incoming_secrets: dict[str, Any] | None,
        clear_fields: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, str]:
        encrypted: dict[str, str] = {
            str(k): str(v)
            for k, v in (existing_encrypted or {}).items()
            if str(k).strip() and str(v or "")
        }
        for raw_ck in clear_fields or ():
            ck = str(raw_ck or "").strip()
            if not ck:
                continue
            if ck in ("*", "__all__", "all"):
                encrypted.clear()
                break
            encrypted.pop(ck, None)
        for raw_k, raw_v in (incoming_secrets or {}).items():
            k = str(raw_k or "").strip()
            if not k or len(k) > 64:
                continue
            if raw_v is None:
                continue
            val_str = str(raw_v)
            if val_str == "" or is_masked_placeholder(val_str):
                # Preserve existing stored secret unless explicitly cleared via clear_fields.
                continue
            encrypted[k] = self._secret_box.encrypt(val_str)
        return encrypted

    def _row_to_proxy(self, row: Any, *, include_secrets: bool = False) -> dict[str, Any]:
        pw = str(row["password"] or "")
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        source_type = str((row["source_type"] if "source_type" in row_keys else None) or "static").strip() or "static"
        provider_kind = str((row["provider_kind"] if "provider_kind" in row_keys else None) or "").strip()
        pool_config = self._parse_json_dict(row["pool_config_json"] if "pool_config_json" in row_keys else None)
        encrypted_secrets = self._parse_json_dict(
            row["encrypted_provider_secrets_json"] if "encrypted_provider_secrets_json" in row_keys else None
        )
        masked_secrets: dict[str, str] = {}
        configured_secret_fields: list[str] = []
        decrypted_secrets: dict[str, str] = {}
        for fname, enc_val in encrypted_secrets.items():
            k = str(fname or "").strip()
            enc_s = str(enc_val or "")
            if not k or not enc_s:
                continue
            try:
                plain = self._secret_box.decrypt(enc_s)
                masked_secrets[k] = mask_secret_value(plain)
                if plain.strip():
                    configured_secret_fields.append(k)
                if include_secrets:
                    decrypted_secrets[k] = plain
            except ValueError:
                masked_secrets[k] = "****(需重填)"
                if include_secrets:
                    decrypted_secrets[k] = ""

        out: dict[str, Any] = {
            "id": row["id"],
            "name": row["name"],
            "sourceType": source_type,
            "providerKind": provider_kind,
            "protocol": row["protocol"],
            "host": row["host"],
            "port": int(row["port"]),
            "username": row["username"] or "",
            "password": pw if include_secrets else "",
            "hasPassword": bool(pw),
            "passwordMasked": "••••••" if pw else "",
            "bypass": row["bypass"] or "",
            "groupName": row["group_name"] or "",
            "enabled": bool(row["enabled"]),
            "isDefault": bool(row["is_default"]),
            "poolConfig": pool_config if source_type == "dynamic_pool" else {},
            "providerSecretsMasked": masked_secrets,
            "configuredSecretFields": configured_secret_fields,
            "lastTest": self._parse_proxy_test_json(row["last_test_json"]),
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }
        if include_secrets:
            out["providerSecrets"] = decrypted_secrets
        return out

    def list_proxies(
        self,
        *,
        enabled_only: bool = False,
        group_name: str | None = None,
        query: str = "",
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        t_px = self._db.t("proxy_profiles")
        criteria: list[str] = []
        params: list[Any] = []
        if enabled_only:
            criteria.append("enabled = 1")
        if group_name and group_name.strip():
            criteria.append("group_name = ?")
            params.append(group_name.strip())
        q = query.strip().lower()
        if q:
            pat = self._db.escape_like(q)
            criteria.append(
                f"({self._db.like_expr('name')} OR {self._db.like_expr('host')} "
                f"OR {self._db.like_expr('group_name')} OR {self._db.like_expr('protocol')} "
                f"OR {self._db.like_expr('source_type')} OR {self._db.like_expr('provider_kind')})"
            )
            params.extend((pat, pat, pat, pat, pat, pat))
        where = f"WHERE {' AND '.join(criteria)}" if criteria else ""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM {t_px} {where} ORDER BY is_default DESC, enabled DESC, updated_at DESC",
                params,
            ).fetchall()
        return [self._row_to_proxy(r, include_secrets=include_secrets) for r in rows]

    def get_proxy(self, proxy_id: str, *, include_secrets: bool = False) -> dict[str, Any]:
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT * FROM {t_px} WHERE id = ?", (proxy_id,)).fetchone()
        if row is None:
            raise KeyError(f"Proxy '{proxy_id}' not found.")
        return self._row_to_proxy(row, include_secrets=include_secrets)

    def resolve_proxy(self, proxy_id: str | None) -> dict[str, Any] | None:
        pid = str(proxy_id or "").strip()
        if not pid:
            return None
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn:
            if pid == "__default__":
                row = conn.execute(
                    f"SELECT * FROM {t_px} WHERE is_default = 1 AND enabled = 1 LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT * FROM {t_px} WHERE id = ? AND enabled = 1 LIMIT 1",
                    (pid,),
                ).fetchone()
                if row is None:
                    row = conn.execute(
                        f"SELECT * FROM {t_px} WHERE name = ? AND enabled = 1 ORDER BY is_default DESC, updated_at DESC LIMIT 1",
                        (pid,),
                    ).fetchone()
        return self._row_to_proxy(row, include_secrets=True) if row is not None else None

    def list_enabled_proxies_internal(self, group_name: str | None = None) -> list[dict[str, Any]]:
        return self.list_proxies(enabled_only=True, group_name=group_name, include_secrets=True)

    def create_proxy(
        self,
        *,
        name: str = "",
        protocol: str | None = None,
        host: str = "",
        port: int = 0,
        username: str = "",
        password: str = "",
        bypass: str = "",
        group_name: str = "",
        enabled: bool = True,
        is_default: bool = False,
        source_type: str = "static",
        provider_kind: str = "",
        pool_config: dict[str, Any] | None = None,
        provider_secrets: dict[str, Any] | None = None,
        clear_provider_secrets: list[str] | None = None,
    ) -> dict[str, Any]:
        from geefox_actuator.browser.proxy import normalize_proxy_protocol, parse_proxy_url

        norm_source = normalize_proxy_source_type(source_type)
        if norm_source == "dynamic_pool":
            norm_provider = str(provider_kind or "").strip().lower()
            norm_proto, norm_pool_cfg = normalize_dynamic_pool_config(
                norm_provider,
                pool_config,
                protocol=protocol,
            )
            clean_host = ""
            port_num = 0
            encrypted_secrets = self._merge_encrypted_provider_secrets(
                {},
                provider_secrets,
                clear_provider_secrets,
            )
            default_label = DYNAMIC_PROXY_PROVIDER_LABELS.get(norm_provider, "动态代理池")
            clean_name = str(name or "").strip() or default_label
        else:
            norm_provider = ""
            norm_proto = normalize_proxy_protocol(protocol or "http")
            clean_host = str(host or "").strip()
            if not clean_host:
                raise ValueError("代理主机地址不能为空。")
            try:
                port_num = int(port)
            except (TypeError, ValueError) as exc:
                raise ValueError("代理端口必须为整数。") from exc
            if not (1 <= port_num <= 65535):
                raise ValueError("代理端口必须在 1–65535 之间。")
            norm_pool_cfg = {}
            encrypted_secrets = {}
            clean_name = str(name or "").strip() or f"{clean_host}:{port_num}"

        pid = f"px_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            if is_default:
                conn.execute(f"UPDATE {t_px} SET is_default = 0")
            self._db.upsert(
                conn,
                "proxy_profiles",
                ("id",),
                {
                    "id": pid,
                    "name": clean_name[:200],
                    "protocol": norm_proto,
                    "host": clean_host[:240],
                    "port": port_num,
                    "username": str(username or "").strip()[:200],
                    "password": str(password or "")[:240],
                    "bypass": str(bypass or "").strip(),
                    "group_name": str(group_name or "").strip()[:100],
                    "enabled": 1 if enabled else 0,
                    "is_default": 1 if is_default else 0,
                    "last_test_json": "{}",
                    "source_type": norm_source,
                    "provider_kind": norm_provider,
                    "pool_config_json": json.dumps(norm_pool_cfg, ensure_ascii=False),
                    "encrypted_provider_secrets_json": json.dumps(encrypted_secrets, ensure_ascii=False),
                    "created_at": now,
                    "updated_at": now,
                },
            )
        return self.get_proxy(pid)

    def update_proxy(
        self,
        proxy_id: str,
        *,
        name: str | None = None,
        protocol: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        clear_password: bool = False,
        bypass: str | None = None,
        group_name: str | None = None,
        enabled: bool | None = None,
        is_default: bool | None = None,
        source_type: str | None = None,
        provider_kind: str | None = None,
        pool_config: dict[str, Any] | None = None,
        provider_secrets: dict[str, Any] | None = None,
        clear_provider_secrets: list[str] | None = None,
    ) -> dict[str, Any]:
        from geefox_actuator.browser.proxy import normalize_proxy_protocol, parse_proxy_url

        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT * FROM {t_px} WHERE id = ?", (proxy_id,)).fetchone()
            if row is None:
                raise KeyError(f"Proxy '{proxy_id}' not found.")

            row_keys = set(row.keys()) if hasattr(row, "keys") else set()
            existing_source = str((row["source_type"] if "source_type" in row_keys else None) or "static")
            existing_provider = str((row["provider_kind"] if "provider_kind" in row_keys else None) or "")
            existing_pool_cfg = self._parse_json_dict(row["pool_config_json"] if "pool_config_json" in row_keys else None)
            existing_enc_secrets = self._parse_json_dict(
                row["encrypted_provider_secrets_json"] if "encrypted_provider_secrets_json" in row_keys else None
            )

            next_source = existing_source if source_type is None else normalize_proxy_source_type(source_type)

            next_user = str(row["username"] if username is None else username).strip()
            if clear_password:
                next_pw = ""
            elif password is not None and password != "" and not is_masked_placeholder(password):
                next_pw = str(password)
            else:
                next_pw = str(row["password"] or "")

            if next_source == "dynamic_pool":
                next_provider = (
                    existing_provider if provider_kind is None else str(provider_kind or "").strip().lower()
                )
                if pool_config is None:
                    merged_pool_raw = dict(existing_pool_cfg) if next_provider == existing_provider else {}
                elif next_provider == existing_provider:
                    merged_pool_raw = {**existing_pool_cfg, **pool_config}
                else:
                    merged_pool_raw = dict(pool_config)
                if (
                    next_provider == "kdl_dps"
                    and protocol is not None
                    and (pool_config is None or "kdlPt" not in pool_config)
                ):
                    merged_pool_raw.pop("kdlPt", None)
                if (
                    next_provider == "generic_http_api"
                    and protocol is not None
                    and (pool_config is None or "defaultProtocol" not in pool_config)
                ):
                    merged_pool_raw["defaultProtocol"] = protocol
                proto_arg = protocol if protocol is not None else (row["protocol"] if next_provider == existing_provider else None)
                next_proto, next_pool_cfg = normalize_dynamic_pool_config(
                    next_provider,
                    merged_pool_raw,
                    protocol=proto_arg,
                )
                next_host = ""
                next_port = 0
                base_secrets = existing_enc_secrets if existing_source == "dynamic_pool" else {}
                next_enc_secrets = self._merge_encrypted_provider_secrets(
                    base_secrets,
                    provider_secrets,
                    clear_provider_secrets,
                )
                default_label = DYNAMIC_PROXY_PROVIDER_LABELS.get(next_provider, "动态代理池")
                next_name = str(row["name"] if name is None else name).strip() or default_label
            else:
                next_provider = ""
                next_proto = row["protocol"] if protocol is None else normalize_proxy_protocol(protocol)
                next_host = str(row["host"] if host is None else host).strip()
                if not next_host:
                    raise ValueError("代理主机地址不能为空。")
                next_port = int(row["port"]) if port is None else int(port)
                if not (1 <= next_port <= 65535):
                    raise ValueError("代理端口必须在 1–65535 之间。")
                next_pool_cfg = {}
                next_enc_secrets = {}
                next_name = str(row["name"] if name is None else name).strip() or f"{next_host}:{next_port}"

            next_bypass = str(row["bypass"] if bypass is None else bypass).strip()
            next_group = str(row["group_name"] if group_name is None else group_name).strip()
            next_enabled = bool(row["enabled"]) if enabled is None else bool(enabled)
            next_default = bool(row["is_default"]) if is_default is None else bool(is_default)

            next_pool_json = json.dumps(next_pool_cfg, ensure_ascii=False)
            next_secrets_json = json.dumps(next_enc_secrets, ensure_ascii=False)
            existing_pool_json = json.dumps(existing_pool_cfg, ensure_ascii=False)
            existing_secrets_json = json.dumps(existing_enc_secrets, ensure_ascii=False)

            endpoint_changed = (
                next_source != existing_source
                or next_provider != existing_provider
                or next_proto != row["protocol"]
                or next_host != row["host"]
                or next_port != int(row["port"])
                or next_user != (row["username"] or "")
                or next_pw != (row["password"] or "")
                or next_pool_json != existing_pool_json
                or next_secrets_json != existing_secrets_json
            )
            last_test_json = "{}" if endpoint_changed else (row["last_test_json"] or "{}")

            if next_default:
                conn.execute(f"UPDATE {t_px} SET is_default = 0 WHERE id != ?", (proxy_id,))

            self._db.upsert(
                conn,
                "proxy_profiles",
                ("id",),
                {
                    "id": proxy_id,
                    "name": next_name[:200],
                    "protocol": next_proto,
                    "host": next_host[:240],
                    "port": next_port,
                    "username": next_user[:200],
                    "password": next_pw[:240],
                    "bypass": next_bypass,
                    "group_name": next_group[:100],
                    "enabled": 1 if next_enabled else 0,
                    "is_default": 1 if next_default else 0,
                    "last_test_json": last_test_json,
                    "source_type": next_source,
                    "provider_kind": next_provider,
                    "pool_config_json": next_pool_json,
                    "encrypted_provider_secrets_json": next_secrets_json,
                    "created_at": row["created_at"],
                    "updated_at": utc_now_iso(),
                },
                update_cols=(
                    "name", "protocol", "host", "port", "username", "password",
                    "bypass", "group_name", "enabled", "is_default", "last_test_json",
                    "source_type", "provider_kind", "pool_config_json", "encrypted_provider_secrets_json",
                    "updated_at",
                ),
            )
        return self.get_proxy(proxy_id)

    def delete_proxy(self, proxy_id: str) -> bool:
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(f"DELETE FROM {t_px} WHERE id = ?", (proxy_id,))
            return int(cur.rowcount or 0) > 0

    def bulk_set_proxies_enabled(self, proxy_ids: list[str], enabled: bool) -> int:
        cleaned = list(dict.fromkeys(str(pid).strip() for pid in proxy_ids if str(pid).strip()))
        if not cleaned:
            return 0
        t_px = self._db.t("proxy_profiles")
        now = utc_now_iso()
        flag = 1 if enabled else 0
        updated = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for start in range(0, len(cleaned), 400):
                chunk = cleaned[start:start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE {t_px} SET enabled = ?, updated_at = ? WHERE id IN ({placeholders})",
                    [flag, now, *chunk],
                )
                updated += int(cur.rowcount or 0)
        return updated

    def bulk_delete_proxies(self, proxy_ids: list[str]) -> int:
        cleaned = list(dict.fromkeys(str(pid).strip() for pid in proxy_ids if str(pid).strip()))
        if not cleaned:
            return 0
        t_px = self._db.t("proxy_profiles")
        deleted = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for start in range(0, len(cleaned), 400):
                chunk = cleaned[start:start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM {t_px} WHERE id IN ({placeholders})", chunk)
                deleted += int(cur.rowcount or 0)
        return deleted

    def set_default_proxy(self, proxy_id: str) -> list[dict[str, Any]]:
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT id FROM {t_px} WHERE id = ?", (proxy_id,)).fetchone()
            if row is None:
                raise KeyError(f"Proxy '{proxy_id}' not found.")
            conn.execute(f"UPDATE {t_px} SET is_default = 0")
            conn.execute(
                f"UPDATE {t_px} SET is_default = 1, updated_at = ? WHERE id = ?",
                (utc_now_iso(), proxy_id),
            )
        return self.list_proxies()

    def bulk_create_proxies(
        self,
        text: str,
        *,
        default_protocol: str = "http",
        group_name: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        from geefox_actuator.browser.proxy import parse_bulk_proxies

        specs, errors = parse_bulk_proxies(text, default_protocol=default_protocol)
        created: list[dict[str, Any]] = []
        for spec in specs:
            created.append(
                self.create_proxy(
                    name=spec.name or f"{spec.host}:{spec.port}",
                    protocol=spec.protocol,
                    host=spec.host,
                    port=spec.port,
                    username=spec.username,
                    password=spec.password,
                    bypass=spec.bypass,
                    group_name=group_name,
                    enabled=enabled,
                    is_default=False,
                )
            )
        return {"created": created, "errors": errors, "proxies": self.list_proxies()}

    def save_proxy_test_result(self, proxy_id: str, test_result: dict[str, Any]) -> dict[str, Any]:
        t_px = self._db.t("proxy_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"UPDATE {t_px} SET last_test_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(test_result, ensure_ascii=False), utc_now_iso(), proxy_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Proxy '{proxy_id}' not found.")
        return self.get_proxy(proxy_id)

    # ── Data Center (emitted_records) ────────────────────────────────────────

    @staticmethod
    def _summarize_record_payload(payload: Any) -> str:
        if isinstance(payload, dict):
            parts: list[str] = []
            for k, v in payload.items():
                if len(parts) >= 4:
                    break
                if isinstance(v, (dict, list)):
                    text = json.dumps(v, ensure_ascii=False, default=str)
                elif v is None:
                    continue
                else:
                    text = str(v).replace("\n", " ").strip()
                if not text:
                    continue
                if len(text) > 48:
                    text = text[:45] + "..."
                parts.append(f"{k}: {text}")
            joined = " · ".join(parts) if parts else json.dumps(payload, ensure_ascii=False, default=str)
        elif isinstance(payload, list):
            joined = json.dumps(payload, ensure_ascii=False, default=str)
        else:
            joined = "" if payload is None else str(payload)
        joined = joined.replace("\r", " ").replace("\n", " ").strip()
        return joined[:217] + "..." if len(joined) > 220 else joined

    @staticmethod
    def _delivery_receipt_key(receipt: dict[str, Any]) -> str:
        kind = str(receipt.get("kind") or "")
        target_id = str(receipt.get("targetId") or "").strip()
        if target_id:
            return f"{kind}:id:{target_id}"
        return f"{kind}:dest:{receipt.get('destination') or ''}"

    @classmethod
    def _compute_has_delivery_error(cls, deliveries: list[dict[str, Any]]) -> int:
        latest: dict[str, dict[str, Any]] = {}
        for item in deliveries:
            if not isinstance(item, dict):
                continue
            latest[cls._delivery_receipt_key(item)] = item
        return 1 if any(d.get("status") == "error" for d in latest.values()) else 0

    @staticmethod
    def _parse_cache_refs(raw: Any) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(raw or "[]")
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict) and item.get("key")]
        except Exception:
            pass
        return []

    @classmethod
    def _row_to_emitted_record(cls, row: Any, *, include_payload: bool = True) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"] or "null")
        except Exception:
            payload = row["payload_json"]
        try:
            deliveries = json.loads(row["deliveries_json"] or "[]")
            if not isinstance(deliveries, list):
                deliveries = []
        except Exception:
            deliveries = []
        try:
            raw_cache_refs = row["cache_refs_json"]
        except (KeyError, IndexError, TypeError):
            raw_cache_refs = None
        try:
            raw_business_key = row["business_key"]
        except (KeyError, IndexError, TypeError):
            raw_business_key = None
        cache_refs = cls._parse_cache_refs(raw_cache_refs)
        out = {
            "id": row["id"],
            "runId": row["run_id"],
            "ruleId": row["rule_id"],
            "ruleName": row["rule_name"],
            "scheduleId": row["schedule_id"],
            "triggerSource": row["trigger_source"] or "manual",
            "nodeId": row["node_id"],
            "datasetName": row["dataset_name"],
            "recordIndex": int(row["record_index"] or 0),
            "businessKey": raw_business_key or None,
            "previewText": row["preview_text"] or "",
            "deliveries": deliveries,
            "hasDeliveryError": bool(row["has_delivery_error"]),
            "emittedAt": row["emitted_at"],
            "cacheRefs": cache_refs,
        }
        if include_payload:
            out["payload"] = payload
        return out

    @staticmethod
    def _extract_field_path(item: Any, field_path: str) -> Any:
        if not field_path:
            return None
        if isinstance(item, dict):
            if field_path in item:
                return item[field_path]
            cur: Any = item
            for part in field_path.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                elif isinstance(cur, (list, tuple)) and part.isdigit():
                    idx = int(part)
                    cur = cur[idx] if 0 <= idx < len(cur) else None
                else:
                    return None
            return cur
        return None

    @classmethod
    def _normalize_business_key(
        cls,
        item: Any,
        *,
        dedupe_key: str | None = None,
        explicit_key: str | None = None,
    ) -> str | None:
        raw_val: Any = explicit_key
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            clean_dk = str(dedupe_key or "").strip()
            if clean_dk:
                raw_val = cls._extract_field_path(item, clean_dk)
            elif isinstance(item, dict) and "record_key" in item:
                raw_val = item.get("record_key")
        if raw_val is None or isinstance(raw_val, (bool, dict, list)):
            return None
        clean = str(raw_val).strip()
        if not clean:
            return None
        if len(clean) > 191:
            return f"sha256:{hashlib.sha256(clean.encode('utf-8')).hexdigest()}"
        return clean

    @staticmethod
    def _merge_cache_refs(existing: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for ref in [*existing, *extra]:
            if not isinstance(ref, dict):
                continue
            key = str(ref.get("key") or "").strip()
            if not key:
                continue
            pid = str(ref.get("profileId") or "").strip()
            pair = (pid, key)
            if pair in seen:
                continue
            seen.add(pair)
            merged.append(ref)
        return merged

    def record_emitted_items(
        self,
        *,
        run_id: str,
        rule_id: str,
        rule_name: str,
        schedule_id: str | None = None,
        trigger_source: str = "manual",
        node_id: str,
        dataset_name: str,
        items: list[Any],
        deliveries: list[dict[str, Any]] | None = None,
        emitted_at: str | None = None,
        cache_refs_per_item: list[list[dict[str, Any]]] | None = None,
        dedupe_key: str | None = None,
        business_keys: list[str | None] | None = None,
        dedup_scope: Literal["rule", "dataset"] = "rule",
    ) -> dict[str, Any]:
        """Idempotently persist emitted items into Data Center.

        - `dedup_scope="rule"` (default, legacy graph flows): dedupes by `(rule_id, dataset_name, business_key)`.
        - `dedup_scope="dataset"` (Code Flows): dedupes across all workflows sharing `(dataset_name, business_key)`.
        """
        if not items:
            return {
                "recordIds": [],
                "persistedItems": [],
                "persistedPairs": [],
                "insertedCount": 0,
                "dedupedCount": 0,
                "persistedCount": 0,
            }
        use_dataset_scope = str(dedup_scope or "rule").strip().lower() == "dataset"
        scope_key_val: str | None = "__dataset__" if use_dataset_scope else None
        ts = emitted_at or utc_now_iso()
        deliveries_list = [d for d in (deliveries or []) if isinstance(d, dict)]
        has_err = self._compute_has_delivery_error(deliveries_list)
        deliveries_raw = json.dumps(deliveries_list, ensure_ascii=False, default=str)
        clean_rule = (rule_name or rule_id or "未命名流程")[:240]
        clean_ds = (dataset_name or "default")[:180]
        clean_src = (trigger_source or "manual")[:48]
        t_rec = self._db.t("emitted_records")

        prepared: list[tuple[int, Any, list[dict[str, Any]], str | None]] = []
        batch_bkey_index: dict[str, int] = {}
        batch_deduped = 0
        for idx, item in enumerate(items):
            item_refs = (
                cache_refs_per_item[idx]
                if cache_refs_per_item is not None and idx < len(cache_refs_per_item)
                else []
            )
            refs_clean = [r for r in item_refs if isinstance(r, dict) and r.get("key")]
            explicit_bk = business_keys[idx] if (business_keys is not None and idx < len(business_keys)) else None
            bkey = self._normalize_business_key(item, dedupe_key=dedupe_key, explicit_key=explicit_bk)
            if bkey is not None and bkey in batch_bkey_index:
                prev_pos = batch_bkey_index[bkey]
                prev_idx, _, prev_refs, _ = prepared[prev_pos]
                prepared[prev_pos] = (prev_idx, item, self._merge_cache_refs(prev_refs, refs_clean), bkey)
                batch_deduped += 1
                continue
            if bkey is not None:
                batch_bkey_index[bkey] = len(prepared)
            prepared.append((idx, item, refs_clean, bkey))

        record_ids: list[str] = []
        persisted_items: list[Any] = []
        persisted_pairs: list[tuple[str, Any]] = []
        inserted_count = 0
        deduped_count = batch_deduped
        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            for idx, item, refs_clean, bkey in prepared:
                payload_raw = json.dumps(item, ensure_ascii=False, default=str)
                preview_text = self._summarize_record_payload(item)
                if bkey is not None:
                    if use_dataset_scope:
                        existing = conn.execute(
                            f"SELECT id, rule_id, cache_refs_json FROM {t_rec} "
                            f"WHERE dataset_name = ? AND business_key = ? "
                            f"ORDER BY CASE WHEN dedup_scope_key = '__dataset__' THEN 0 WHEN rule_id = ? THEN 1 ELSE 2 END, emitted_at DESC LIMIT 1",
                            (clean_ds, bkey, rule_id),
                        ).fetchone()
                    else:
                        existing = conn.execute(
                            f"SELECT id, rule_id, cache_refs_json FROM {t_rec} "
                            f"WHERE rule_id = ? AND dataset_name = ? AND business_key = ?",
                            (rule_id, clean_ds, bkey),
                        ).fetchone()
                    if existing is not None:
                        existing_id = str(existing["id"])
                        merged_refs = self._merge_cache_refs(
                            self._parse_cache_refs(existing["cache_refs_json"]),
                            refs_clean,
                        )
                        next_rule_id = str(existing["rule_id"])
                        if use_dataset_scope and next_rule_id != rule_id:
                            collision = conn.execute(
                                f"SELECT 1 FROM {t_rec} WHERE rule_id = ? AND dataset_name = ? AND business_key = ? AND id != ? LIMIT 1",
                                (rule_id, clean_ds, bkey, existing_id),
                            ).fetchone()
                            if collision is None:
                                next_rule_id = rule_id
                        conn.execute(
                            f"""
                            UPDATE {t_rec}
                            SET run_id = ?, rule_id = ?, rule_name = ?, schedule_id = ?, trigger_source = ?,
                                node_id = ?, record_index = ?, payload_json = ?, preview_text = ?,
                                deliveries_json = ?, has_delivery_error = ?, emitted_at = ?,
                                cache_refs_json = ?, dedup_scope_key = coalesce(?, dedup_scope_key)
                            WHERE id = ?
                            """,
                            (
                                run_id,
                                next_rule_id,
                                clean_rule,
                                schedule_id,
                                clean_src,
                                node_id,
                                idx,
                                payload_raw,
                                preview_text,
                                deliveries_raw,
                                has_err,
                                ts,
                                json.dumps(merged_refs, ensure_ascii=False, default=str),
                                scope_key_val,
                                existing_id,
                            ),
                        )
                        record_ids.append(existing_id)
                        persisted_items.append(item)
                        persisted_pairs.append((existing_id, item))
                        deduped_count += 1
                        continue

                    rec_id = f"rec_{uuid.uuid4().hex[:12]}"
                    refs_raw = json.dumps(refs_clean, ensure_ascii=False, default=str)
                    if self._db.engine == "mysql":
                        conn.execute(
                            f"""
                            INSERT INTO {t_rec} (
                                id, run_id, rule_id, rule_name, schedule_id, trigger_source,
                                node_id, dataset_name, record_index, payload_json, preview_text,
                                deliveries_json, has_delivery_error, emitted_at, cache_refs_json,
                                business_key, dedup_scope_key
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON DUPLICATE KEY UPDATE
                                run_id = VALUES(run_id), rule_name = VALUES(rule_name),
                                schedule_id = VALUES(schedule_id), trigger_source = VALUES(trigger_source),
                                node_id = VALUES(node_id), record_index = VALUES(record_index),
                                payload_json = VALUES(payload_json), preview_text = VALUES(preview_text),
                                deliveries_json = VALUES(deliveries_json),
                                has_delivery_error = VALUES(has_delivery_error),
                                emitted_at = VALUES(emitted_at), cache_refs_json = VALUES(cache_refs_json),
                                dedup_scope_key = coalesce(VALUES(dedup_scope_key), dedup_scope_key)
                            """,
                            (
                                rec_id, run_id, rule_id, clean_rule, schedule_id, clean_src,
                                node_id, clean_ds, idx, payload_raw, preview_text,
                                deliveries_raw, has_err, ts, refs_raw, bkey, scope_key_val,
                            ),
                        )
                    elif use_dataset_scope:
                        conn.execute(
                            f"""
                            INSERT INTO {t_rec} (
                                id, run_id, rule_id, rule_name, schedule_id, trigger_source,
                                node_id, dataset_name, record_index, payload_json, preview_text,
                                deliveries_json, has_delivery_error, emitted_at, cache_refs_json,
                                business_key, dedup_scope_key
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(dedup_scope_key, dataset_name, business_key)
                            WHERE dedup_scope_key IS NOT NULL AND dedup_scope_key != '' AND business_key IS NOT NULL AND business_key != ''
                            DO UPDATE SET
                                run_id = excluded.run_id, rule_name = excluded.rule_name,
                                schedule_id = excluded.schedule_id, trigger_source = excluded.trigger_source,
                                node_id = excluded.node_id, record_index = excluded.record_index,
                                payload_json = excluded.payload_json, preview_text = excluded.preview_text,
                                deliveries_json = excluded.deliveries_json,
                                has_delivery_error = excluded.has_delivery_error,
                                emitted_at = excluded.emitted_at, cache_refs_json = excluded.cache_refs_json
                            """,
                            (
                                rec_id, run_id, rule_id, clean_rule, schedule_id, clean_src,
                                node_id, clean_ds, idx, payload_raw, preview_text,
                                deliveries_raw, has_err, ts, refs_raw, bkey, scope_key_val,
                            ),
                        )
                    else:
                        conn.execute(
                            f"""
                            INSERT INTO {t_rec} (
                                id, run_id, rule_id, rule_name, schedule_id, trigger_source,
                                node_id, dataset_name, record_index, payload_json, preview_text,
                                deliveries_json, has_delivery_error, emitted_at, cache_refs_json,
                                business_key, dedup_scope_key
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                            ON CONFLICT(rule_id, dataset_name, business_key)
                            WHERE business_key IS NOT NULL AND business_key != ''
                            DO UPDATE SET
                                run_id = excluded.run_id, rule_name = excluded.rule_name,
                                schedule_id = excluded.schedule_id, trigger_source = excluded.trigger_source,
                                node_id = excluded.node_id, record_index = excluded.record_index,
                                payload_json = excluded.payload_json, preview_text = excluded.preview_text,
                                deliveries_json = excluded.deliveries_json,
                                has_delivery_error = excluded.has_delivery_error,
                                emitted_at = excluded.emitted_at, cache_refs_json = excluded.cache_refs_json
                            """,
                            (
                                rec_id, run_id, rule_id, clean_rule, schedule_id, clean_src,
                                node_id, clean_ds, idx, payload_raw, preview_text,
                                deliveries_raw, has_err, ts, refs_raw, bkey,
                            ),
                        )
                    if use_dataset_scope:
                        actual = conn.execute(
                            f"SELECT id FROM {t_rec} WHERE dedup_scope_key = ? AND dataset_name = ? AND business_key = ?",
                            (scope_key_val, clean_ds, bkey),
                        ).fetchone()
                    else:
                        actual = conn.execute(
                            f"SELECT id FROM {t_rec} WHERE rule_id = ? AND dataset_name = ? AND business_key = ?",
                            (rule_id, clean_ds, bkey),
                        ).fetchone()
                    final_id = str(actual["id"]) if actual is not None else rec_id
                    record_ids.append(final_id)
                    persisted_items.append(item)
                    persisted_pairs.append((final_id, item))
                    if final_id == rec_id:
                        inserted_count += 1
                    else:
                        deduped_count += 1
                else:
                    rec_id = f"rec_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        f"""
                        INSERT INTO {t_rec} (
                            id, run_id, rule_id, rule_name, schedule_id, trigger_source,
                            node_id, dataset_name, record_index, payload_json, preview_text,
                            deliveries_json, has_delivery_error, emitted_at, cache_refs_json,
                            business_key, dedup_scope_key
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                        """,
                        (
                            rec_id,
                            run_id,
                            rule_id,
                            clean_rule,
                            schedule_id,
                            clean_src,
                            node_id,
                            clean_ds,
                            idx,
                            payload_raw,
                            preview_text,
                            deliveries_raw,
                            has_err,
                            ts,
                            json.dumps(refs_clean, ensure_ascii=False, default=str),
                        ),
                    )
                    record_ids.append(rec_id)
                    persisted_items.append(item)
                    persisted_pairs.append((rec_id, item))
                    inserted_count += 1

        self._invalidate_emitted_summary(only_if_small=True)
        self._notify_change(
            "data",
            "inserted",
            run_id,
            {
                "ruleId": rule_id,
                "datasetName": clean_ds,
                "count": len(record_ids),
                "insertedCount": inserted_count,
                "dedupedCount": deduped_count,
                "dedupScope": "dataset" if use_dataset_scope else "rule",
            },
        )
        return {
            "recordIds": record_ids,
            "persistedItems": persisted_items,
            "persistedPairs": persisted_pairs,
            "insertedCount": inserted_count,
            "dedupedCount": deduped_count,
            "persistedCount": len(record_ids),
        }

    def insert_emitted_records(
        self,
        *,
        run_id: str,
        rule_id: str,
        rule_name: str,
        schedule_id: str | None = None,
        trigger_source: str = "manual",
        node_id: str,
        dataset_name: str,
        items: list[Any],
        deliveries: list[dict[str, Any]] | None = None,
        emitted_at: str | None = None,
        cache_refs_per_item: list[list[dict[str, Any]]] | None = None,
        dedupe_key: str | None = None,
        business_keys: list[str | None] | None = None,
        dedup_scope: Literal["rule", "dataset"] = "rule",
    ) -> list[str]:
        res = self.record_emitted_items(
            run_id=run_id,
            rule_id=rule_id,
            rule_name=rule_name,
            schedule_id=schedule_id,
            trigger_source=trigger_source,
            node_id=node_id,
            dataset_name=dataset_name,
            items=items,
            deliveries=deliveries,
            emitted_at=emitted_at,
            cache_refs_per_item=cache_refs_per_item,
            dedupe_key=dedupe_key,
            business_keys=business_keys,
            dedup_scope=dedup_scope,
        )
        return list(res["recordIds"])

    def attach_emitted_record_cache_refs(self, updates: dict[str, list[dict[str, Any]]]) -> int:
        if not updates:
            return 0
        t_rec = self._db.t("emitted_records")
        updated = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for record_id, extra_refs in updates.items():
                if not extra_refs:
                    continue
                row = conn.execute(f"SELECT cache_refs_json FROM {t_rec} WHERE id = ?", (record_id,)).fetchone()
                if row is None:
                    continue
                existing = self._parse_cache_refs(row["cache_refs_json"])
                merged: list[dict[str, Any]] = []
                seen: set[tuple[str, str]] = set()
                for ref in [*existing, *extra_refs]:
                    if not isinstance(ref, dict):
                        continue
                    key = str(ref.get("key") or "").strip()
                    if not key:
                        continue
                    pid = str(ref.get("profileId") or "").strip()
                    pair = (pid, key)
                    if pair in seen:
                        continue
                    seen.add(pair)
                    merged.append(ref)
                if len(merged) != len(existing):
                    conn.execute(
                        f"UPDATE {t_rec} SET cache_refs_json = ? WHERE id = ?",
                        (json.dumps(merged, ensure_ascii=False, default=str), record_id),
                    )
                    updated += 1
        return updated

    @staticmethod
    def _parse_date_bound(raw: str | None, *, end_of_day: bool = False) -> str | None:
        if not raw or not str(raw).strip():
            return None
        val = str(raw).strip()
        try:
            if len(val) == 10 and val[4] == "-" and val[7] == "-":
                dt = datetime.strptime(val, "%Y-%m-%d")
                if end_of_day:
                    dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
                return dt.astimezone().astimezone(timezone.utc).isoformat()
            parsed = datetime.fromisoformat(val.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            return parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            return val

    def _build_emitted_where(
        self,
        *,
        query: str = "",
        rule_id: str | None = None,
        dataset_name: str | None = None,
        run_id: str | None = None,
        trigger_source: str | None = None,
        has_delivery_error: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> tuple[str, list[Any]]:
        criteria: list[str] = []
        params: list[Any] = []
        if rule_id and rule_id != "all":
            criteria.append("rule_id = ?")
            params.append(rule_id)
        if dataset_name and dataset_name != "all":
            criteria.append("dataset_name = ?")
            params.append(dataset_name)
        if run_id:
            criteria.append("run_id = ?")
            params.append(run_id)
        if trigger_source and trigger_source != "all":
            criteria.append("trigger_source = ?")
            params.append(trigger_source)
        if has_delivery_error is True:
            criteria.append("has_delivery_error = 1")
        elif has_delivery_error is False:
            criteria.append("has_delivery_error = 0")
        bound_from = self._parse_date_bound(date_from, end_of_day=False)
        bound_to = self._parse_date_bound(date_to, end_of_day=True)
        if bound_from:
            criteria.append("emitted_at >= ?")
            params.append(bound_from)
        if bound_to:
            criteria.append("emitted_at <= ?")
            params.append(bound_to)
        q = query.strip()
        if q:
            like_q = self._db.escape_like(q)
            criteria.append(
                f"({self._db.like_expr('preview_text')} OR {self._db.like_expr('payload_json')} "
                f"OR {self._db.like_expr('rule_name')} OR {self._db.like_expr('dataset_name')} "
                f"OR {self._db.like_expr('run_id')})"
            )
            params.extend((like_q, like_q, like_q, like_q, like_q))
        where = f"WHERE {' AND '.join(criteria)}" if criteria else ""
        return where, params

    def list_dataset_payloads(
        self,
        dataset_name: str,
        *,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Lightweight read-only paginated payload scan for one dataset (no cross-dataset stats)."""
        ds = str(dataset_name or "").strip()
        if not ds:
            raise ValueError("dataset_name 不能为空。")
        safe_limit = max(1, min(1000, int(limit or 500)))
        safe_offset = max(0, int(offset or 0))
        t_rec = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn:
            total_row = conn.execute(
                f"SELECT count(*) AS cnt FROM {t_rec} WHERE dataset_name = ?",
                (ds,),
            ).fetchone()
            total = int(total_row["cnt"] or 0) if total_row else 0
            rows = conn.execute(
                f"""
                SELECT payload_json FROM {t_rec}
                WHERE dataset_name = ?
                ORDER BY emitted_at ASC, record_index ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (ds, safe_limit, safe_offset),
            ).fetchall()
        items: list[Any] = []
        for row in rows:
            try:
                items.append(json.loads(row["payload_json"] or "null"))
            except Exception:
                items.append(None)
        return {
            "dataset": ds,
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "hasMore": (safe_offset + len(items)) < total,
        }

    def _invalidate_emitted_summary(self, *, only_if_small: bool = False) -> None:
        with self._lock:
            if not only_if_small:
                self._emitted_summary_cache = None
                return
            cached = self._emitted_summary_cache
            if cached is None:
                return
            total_records = int(((cached[2].get("stats") or {}).get("totalRecords")) or 0)
            if total_records < 5000:
                self._emitted_summary_cache = None

    def emitted_data_summary(self, *, force_refresh: bool = False) -> dict[str, Any]:
        """Fast index-only aggregate summary for Data Center / bootstrap with short TTL caching."""
        local_today_utc = (
            datetime.now()
            .astimezone()
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .astimezone(timezone.utc)
            .isoformat()
        )
        with self._lock:
            cached = self._emitted_summary_cache
            if (
                not force_refresh
                and cached is not None
                and cached[1] == local_today_utc
                and (time.monotonic() - cached[0]) < self._emitted_summary_ttl_sec
            ):
                data = cached[2]
                return {
                    "stats": dict(data["stats"]),
                    "ruleOptions": [dict(r) for r in data["ruleOptions"]],
                    "datasetOptions": [dict(d) for d in data["datasetOptions"]],
                }

        t_rec = self._db.t("emitted_records")
        t_rules = self._db.t("rules")
        with self._lock, closing(self._connect()) as conn:
            ds_rows = conn.execute(
                f"""
                SELECT dataset_name, rule_id, count(*) AS cnt
                FROM {t_rec}
                GROUP BY dataset_name, rule_id
                ORDER BY cnt DESC, dataset_name ASC
                """
            ).fetchall()
            today_row = conn.execute(
                f"SELECT count(*) AS cnt FROM {t_rec} WHERE emitted_at >= ?",
                (local_today_utc,),
            ).fetchone()
            err_row = conn.execute(
                f"SELECT count(*) AS cnt FROM {t_rec} WHERE has_delivery_error = 1"
            ).fetchone()
            rule_name_rows = conn.execute(f"SELECT id, name FROM {t_rules}").fetchall()
            rule_names: dict[str, str] = {
                str(r["id"]): str(r["name"] or r["id"])
                for r in rule_name_rows
                if r["id"]
            }

            total_records = 0
            rule_counts: dict[str, int] = {}
            dataset_options: list[dict[str, Any]] = []
            for row in ds_rows:
                cnt = int(row["cnt"] or 0)
                rid = str(row["rule_id"] or "")
                ds_name = str(row["dataset_name"] or "")
                total_records += cnt
                rule_counts[rid] = rule_counts.get(rid, 0) + cnt
                dataset_options.append({"datasetName": ds_name, "ruleId": rid, "count": cnt})

            for rid in rule_counts:
                if rid and rid not in rule_names:
                    fallback = conn.execute(
                        f"SELECT rule_name FROM {t_rec} WHERE rule_id = ? LIMIT 1",
                        (rid,),
                    ).fetchone()
                    rule_names[rid] = (
                        str(fallback["rule_name"])
                        if fallback is not None and fallback["rule_name"]
                        else rid
                    )

            rule_options = [
                {"ruleId": rid, "ruleName": rule_names.get(rid, rid), "count": cnt}
                for rid, cnt in rule_counts.items()
            ]
            rule_options.sort(key=lambda item: (-item["count"], str(item["ruleName"])))

            summary = {
                "stats": {
                    "totalRecords": total_records,
                    "todayRecords": int(today_row["cnt"] or 0) if today_row else 0,
                    "datasetCount": len(dataset_options),
                    "deliveryErrorCount": int(err_row["cnt"] or 0) if err_row else 0,
                    "storageEngine": self._db.engine,
                    "storageSummary": describe_storage_engine(self._db.config),
                },
                "ruleOptions": rule_options,
                "datasetOptions": dataset_options,
            }
            self._emitted_summary_cache = (time.monotonic(), local_today_utc, summary)
            return {
                "stats": dict(summary["stats"]),
                "ruleOptions": [dict(r) for r in summary["ruleOptions"]],
                "datasetOptions": [dict(d) for d in summary["datasetOptions"]],
            }

    def query_emitted_records(
        self,
        *,
        query: str = "",
        rule_id: str | None = None,
        dataset_name: str | None = None,
        run_id: str | None = None,
        trigger_source: str | None = None,
        has_delivery_error: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        t_rec = self._db.t("emitted_records")
        where, params = self._build_emitted_where(
            query=query,
            rule_id=rule_id,
            dataset_name=dataset_name,
            run_id=run_id,
            trigger_source=trigger_source,
            has_delivery_error=has_delivery_error,
            date_from=date_from,
            date_to=date_to,
        )
        summary = self.emitted_data_summary()
        norm_rule = rule_id if (rule_id and rule_id != "all") else None
        norm_ds = dataset_name if (dataset_name and dataset_name != "all") else None
        norm_trigger = trigger_source if (trigger_source and trigger_source != "all") else None
        can_use_summary_total = (
            not query.strip()
            and not run_id
            and not norm_trigger
            and has_delivery_error is None
            and not date_from
            and not date_to
        )
        with self._lock, closing(self._connect()) as conn:
            if not where:
                total = int(summary["stats"]["totalRecords"])
            elif can_use_summary_total:
                total = sum(
                    int(opt["count"] or 0)
                    for opt in summary["datasetOptions"]
                    if (not norm_rule or opt["ruleId"] == norm_rule)
                    and (not norm_ds or opt["datasetName"] == norm_ds)
                )
            else:
                total_row = conn.execute(f"SELECT count(*) AS cnt FROM {t_rec} {where}", params).fetchone()
                total = int(total_row["cnt"] or 0) if total_row else 0

            page_rows = conn.execute(
                f"""
                SELECT * FROM {t_rec}
                {where}
                ORDER BY emitted_at DESC, record_index DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, min(200, int(limit))), max(0, int(offset))],
            ).fetchall()

            columns: list[str] = []
            if norm_rule or norm_ds:
                sample_rows = page_rows[:100]
                seen_cols: set[str] = set()
                for row in sample_rows:
                    try:
                        parsed = json.loads(row["payload_json"] or "null")
                    except Exception:
                        parsed = None
                    if isinstance(parsed, dict):
                        for k in parsed.keys():
                            key_str = str(k)
                            if key_str not in seen_cols:
                                seen_cols.add(key_str)
                                columns.append(key_str)
                                if len(columns) >= 24:
                                    break
                    if len(columns) >= 24:
                        break

        return {
            "records": [self._row_to_emitted_record(r, include_payload=True) for r in page_rows],
            "total": total,
            "columns": columns,
            "stats": summary["stats"],
            "ruleOptions": summary["ruleOptions"],
            "datasetOptions": summary["datasetOptions"],
        }

    @staticmethod
    def _emitted_scope(dataset_name, rule_id, excluded_rules=()):
        if isinstance(dataset_name, tuple):
            clauses = [f"dataset_name IN ({','.join('?' for _ in dataset_name)})"]
            params = list(dataset_name)
        else:
            clauses = ["dataset_name = ?"]
            params = [dataset_name.strip()]
        if excluded_rules:
            clauses.append(f"rule_id NOT IN ({','.join('?' for _ in excluded_rules)})")
            params.extend(excluded_rules)
        if rule_id and rule_id.strip():
            clauses.append("rule_id = ?")
            params.append(rule_id.strip())
        return clauses, params

    def _emitted_lower(self, conn, clauses, params, ts, index, rid):
        """Resolve legacy time + ID once. Never order an ID ahead of record_index."""
        if ts is None:
            if rid or index is not None:
                raise ValueError("afterEmittedAt is required with a record cursor")
            return None
        if not rid:
            if index is not None:
                raise ValueError("afterRecordId is required with afterRecordIndex")
            clauses.append("emitted_at > ?")
            params.append(ts)
            return [ts, None, None]
        if index is None:
            rows = conn.execute(
                f"SELECT record_index FROM {self._db.t('emitted_records')} WHERE {' AND '.join(clauses)} "
                "AND emitted_at = ? AND id = ? LIMIT 2", [*params, ts, rid],
            ).fetchall()
            if len(rows) != 1:
                raise ValueError("Cannot resolve legacy cursor to a unique record")
            index = rows[0]["record_index"]
        clauses.append("emitted_at >= ? AND (emitted_at,record_index,id) > (?,?,?)")
        params.extend([ts, ts, int(index), rid])
        return [ts, int(index), rid]

    def emitted_window(self, *, dataset_name: str | tuple[str, ...], rule_id: str | None = None,
                       lower=None, offset: int = 0, by_id: bool = False, excluded_rules=()) -> dict[str, Any]:
        """Freeze H/J and locate the one-off offset in source collation order."""
        table = self._db.t("emitted_records")
        clauses, params = self._emitted_scope(dataset_name, rule_id, excluded_rules)
        with self._lock, closing(self._connect()) as conn:
            if by_id:
                if self._db.engine == "mysql":
                    table += " FORCE INDEX (PRIMARY)"
                row = conn.execute(
                    f"SELECT id FROM {table} WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT 1", params,
                ).fetchone()
                return {"after": None, "high": row["id"] if row else None}
            after = self._emitted_lower(conn, clauses, params, *(lower or (None, None, None)))
            sql = f"SELECT emitted_at,record_index,id FROM {table} WHERE {' AND '.join(clauses)} "
            row = conn.execute(sql + "ORDER BY emitted_at DESC,record_index DESC,id DESC LIMIT 1", params).fetchone()
            high = [row["emitted_at"], row["record_index"], row["id"]] if row else None
            if high and offset > 0:
                row = conn.execute(
                    sql + "AND (emitted_at,record_index,id) <= (?,?,?) "
                    "ORDER BY emitted_at,record_index,id LIMIT 1 OFFSET ?", [*params, *high, offset - 1],
                ).fetchone()
                after = [row["emitted_at"], row["record_index"], row["id"]] if row else high
            return {"after": after, "high": high}

    def query_emitted_records_cursor(
        self,
        *,
        dataset_name: str,
        rule_id: str | None = None,
        after_emitted_at: str | None = None,
        after_record_index: int | None = None,
        after_id: str | None = None,
        offset: int = 0,
        limit: int = 256,
        high: list | None = None,
        excluded_rules=(),
    ) -> dict[str, Any]:
        table = self._db.t("emitted_records")
        clauses, params = self._emitted_scope(dataset_name, rule_id, excluded_rules)
        page_size = max(1, min(1000, int(limit)))
        with self._lock, closing(self._connect()) as conn:
            after = self._emitted_lower(conn, clauses, params, after_emitted_at, after_record_index, after_id)
            if high is not None:
                clauses.append("(emitted_at,record_index,id) <= (?,?,?)")
                params.extend(high)
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {' AND '.join(clauses)} "
                "ORDER BY emitted_at,record_index,id LIMIT ? OFFSET ?",
                [*params, page_size, 0 if after else max(0, int(offset))],
            ).fetchall()
            records = [self._row_to_emitted_record(r) for r in rows]
        cursor = None
        if records:
            last = records[-1]
            cursor = dict(afterEmittedAt=last["emittedAt"], afterRecordIndex=last["recordIndex"],
                          afterRecordId=last["id"])
        return {"records": records, "nextCursor": cursor, "hasMore": len(records) >= page_size}

    def scan_emitted_ids(self, *, dataset_name: str | tuple[str, ...], rule_id: str | None,
                         after: str | None, high: str | None, excluded_rules=()) -> list[dict[str, Any]]:
        if high is None:
            return []
        table = self._db.t("emitted_records")
        if self._db.engine == "mysql":
            table += " FORCE INDEX (PRIMARY)"
        elif self._db.engine == "sqlite":
            table += " INDEXED BY sqlite_autoindex_" + table + "_1"
        clauses, params = self._emitted_scope(dataset_name, rule_id, excluded_rules)
        if after is not None:
            clauses.append("id > ?")
            params.append(after)
        clauses.append("id <= ?")
        params.append(high)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE {' AND '.join(clauses)} ORDER BY id LIMIT 256", params,
            ).fetchall()
            return [self._row_to_emitted_record(r) for r in rows]

    def read_emitted_ids(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """One fresh view for source validation, including records that moved out of scope."""
        if not ids:
            return {}
        if len(ids) > 256:
            raise ValueError("Read at most one page of IDs")
        table = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE id IN ({','.join('?' for _ in ids)})", ids,
            ).fetchall()
            return {r["id"]: self._row_to_emitted_record(r) for r in rows}

    def get_emitted_record(self, record_id: str) -> dict[str, Any]:
        t_rec = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(f"SELECT * FROM {t_rec} WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            raise KeyError(f"Record '{record_id}' not found.")
        return self._row_to_emitted_record(row, include_payload=True)

    def select_emitted_records(
        self,
        *,
        record_ids: list[str] | None = None,
        query: str = "",
        rule_id: str | None = None,
        dataset_name: str | None = None,
        run_id: str | None = None,
        trigger_source: str | None = None,
        has_delivery_error: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        max_rows: int = 50000,
    ) -> list[dict[str, Any]]:
        t_rec = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn:
            if record_ids is not None:
                cleaned = [str(rid).strip() for rid in record_ids if str(rid).strip()]
                if not cleaned:
                    return []
                out: list[dict[str, Any]] = []
                for start in range(0, len(cleaned), 400):
                    chunk = cleaned[start:start + 400]
                    placeholders = ", ".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT * FROM {t_rec} WHERE id IN ({placeholders}) ORDER BY emitted_at DESC, record_index ASC",
                        chunk,
                    ).fetchall()
                    out.extend(self._row_to_emitted_record(r, include_payload=True) for r in rows)
                return out[:max_rows]
            where, params = self._build_emitted_where(
                query=query,
                rule_id=rule_id,
                dataset_name=dataset_name,
                run_id=run_id,
                trigger_source=trigger_source,
                has_delivery_error=has_delivery_error,
                date_from=date_from,
                date_to=date_to,
            )
            rows = conn.execute(
                f"SELECT * FROM {t_rec} {where} ORDER BY emitted_at DESC, record_index ASC LIMIT ?",
                [*params, max(1, int(max_rows))],
            ).fetchall()
            return [self._row_to_emitted_record(r, include_payload=True) for r in rows]

    def delete_emitted_records(
        self,
        *,
        record_ids: list[str] | None = None,
        query: str = "",
        rule_id: str | None = None,
        dataset_name: str | None = None,
        run_id: str | None = None,
        trigger_source: str | None = None,
        has_delivery_error: bool | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> int:
        t_rec = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn, conn:
            if record_ids is not None:
                cleaned = [str(rid).strip() for rid in record_ids if str(rid).strip()]
                if not cleaned:
                    return 0
                deleted = 0
                for start in range(0, len(cleaned), 400):
                    chunk = cleaned[start:start + 400]
                    placeholders = ", ".join("?" for _ in chunk)
                    cur = conn.execute(f"DELETE FROM {t_rec} WHERE id IN ({placeholders})", chunk)
                    deleted += int(cur.rowcount or 0)
                self._emitted_summary_cache = None
                return deleted
            where, params = self._build_emitted_where(
                query=query,
                rule_id=rule_id,
                dataset_name=dataset_name,
                run_id=run_id,
                trigger_source=trigger_source,
                has_delivery_error=has_delivery_error,
                date_from=date_from,
                date_to=date_to,
            )
            cur = conn.execute(f"DELETE FROM {t_rec} {where}", params)
            self._emitted_summary_cache = None
            return int(cur.rowcount or 0)

    def append_record_delivery(self, record_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        t_rec = self._db.t("emitted_records")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(f"SELECT deliveries_json FROM {t_rec} WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                raise KeyError(f"Record '{record_id}' not found.")
            try:
                deliveries = json.loads(row["deliveries_json"] or "[]")
                if not isinstance(deliveries, list):
                    deliveries = []
            except Exception:
                deliveries = []
            deliveries.append(dict(receipt))
            has_err = self._compute_has_delivery_error(deliveries)
            conn.execute(
                f"UPDATE {t_rec} SET deliveries_json = ?, has_delivery_error = ? WHERE id = ?",
                (json.dumps(deliveries, ensure_ascii=False, default=str), has_err, record_id),
            )
            self._emitted_summary_cache = None
        return self.get_emitted_record(record_id)

    # ── Generic Encrypted API Secret Profiles ────────────────────────────────

    def _row_to_secret_profile_masked(self, row: Any) -> dict[str, Any]:
        try:
            encrypted = json.loads(row["encrypted_fields_json"] or "{}")
            if not isinstance(encrypted, dict):
                encrypted = {}
        except Exception:
            encrypted = {}
        try:
            field_names = json.loads(row["field_names_json"] or "[]")
            if not isinstance(field_names, list):
                field_names = list(encrypted.keys())
        except Exception:
            field_names = list(encrypted.keys())
        ordered_names = list(dict.fromkeys([str(k) for k in field_names if str(k)] + [str(k) for k in encrypted.keys()]))
        masked_fields: dict[str, str] = {}
        configured_fields: list[str] = []
        for fname in ordered_names:
            enc_val = str(encrypted.get(fname) or "")
            if not enc_val:
                masked_fields[fname] = ""
                continue
            try:
                plain = self._secret_box.decrypt(enc_val)
                masked_fields[fname] = mask_secret_value(plain)
                if plain.strip():
                    configured_fields.append(fname)
            except ValueError:
                masked_fields[fname] = "****(需重填)"
        return {
            "id": row["id"],
            "name": row["name"],
            "description": row["description"] or "",
            "fieldNames": ordered_names,
            "maskedFields": masked_fields,
            "configuredFields": configured_fields,
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def list_secret_profiles(self) -> list[dict[str, Any]]:
        t_sec = self._db.t("secret_profiles")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM {t_sec} ORDER BY name ASC").fetchall()
        return [self._row_to_secret_profile_masked(r) for r in rows]

    def get_secret_profile(self, name_or_id: str) -> dict[str, Any]:
        key = str(name_or_id or "").strip()
        t_sec = self._db.t("secret_profiles")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT * FROM {t_sec} WHERE name = ? OR id = ? LIMIT 1",
                (key, key),
            ).fetchone()
        if row is None:
            raise KeyError(f"Secret profile '{key}' not found.")
        return self._row_to_secret_profile_masked(row)

    def resolve_secret_profile(self, name_or_id: str) -> dict[str, str]:
        """Internal-only decrypted lookup for execution workers. NEVER expose over REST/MCP."""
        key = str(name_or_id or "").strip()
        t_sec = self._db.t("secret_profiles")
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT encrypted_fields_json, field_names_json FROM {t_sec} WHERE name = ? OR id = ? LIMIT 1",
                (key, key),
            ).fetchone()
        if row is None:
            raise KeyError(f"Secret profile '{key}' not found.")
        encrypted = json.loads(row["encrypted_fields_json"] or "{}")
        field_names = json.loads(row["field_names_json"] or "[]")
        out: dict[str, str] = {}
        for fname in list(dict.fromkeys([*(field_names if isinstance(field_names, list) else []), *(encrypted.keys() if isinstance(encrypted, dict) else [])])):
            enc_val = str((encrypted or {}).get(fname) or "")
            out[str(fname)] = self._secret_box.decrypt(enc_val) if enc_val else ""
        return out

    def save_secret_profile(
        self,
        name: str,
        *,
        description: str | None = None,
        fields: dict[str, Any] | None = None,
        delete_fields: list[str] | None = None,
        lookup_key: str | None = None,
        create_only: bool = False,
    ) -> dict[str, Any]:
        clean_name = validate_secret_profile_name(name)
        now = utc_now_iso()
        t_sec = self._db.t("secret_profiles")
        search_key = str(lookup_key or clean_name).strip()

        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                f"SELECT * FROM {t_sec} WHERE name = ? OR id = ? LIMIT 1",
                (search_key, search_key),
            ).fetchone()
            if existing is None and search_key != clean_name:
                existing = conn.execute(
                    f"SELECT * FROM {t_sec} WHERE name = ? LIMIT 1",
                    (clean_name,),
                ).fetchone()

            if existing is not None:
                if create_only:
                    raise SecretProfileConflictError(clean_name)
                if existing["name"] != clean_name:
                    conflict = conn.execute(
                        f"SELECT 1 FROM {t_sec} WHERE name = ? AND id != ? LIMIT 1",
                        (clean_name, existing["id"]),
                    ).fetchone()
                    if conflict is not None:
                        raise SecretProfileConflictError(clean_name)
                pid = str(existing["id"])
                created_at = str(existing["created_at"])
                next_desc = str(existing["description"] or "") if description is None else str(description).strip()
                try:
                    encrypted = json.loads(existing["encrypted_fields_json"] or "{}")
                    if not isinstance(encrypted, dict):
                        encrypted = {}
                except Exception:
                    encrypted = {}
                try:
                    existing_names = json.loads(existing["field_names_json"] or "[]")
                    if not isinstance(existing_names, list):
                        existing_names = []
                except Exception:
                    existing_names = []
            else:
                pid = f"sec_{uuid.uuid4().hex[:12]}"
                created_at = now
                next_desc = str(description or "").strip()
                encrypted = {}
                existing_names = []

            field_order: list[str] = [str(k) for k in existing_names if str(k)]
            for k in encrypted.keys():
                if str(k) not in field_order:
                    field_order.append(str(k))

            for del_k in delete_fields or ():
                dk = str(del_k or "").strip()
                if not dk:
                    continue
                encrypted.pop(dk, None)
                field_order = [k for k in field_order if k != dk]

            for raw_k, raw_v in (fields or {}).items():
                k = str(raw_k or "").strip()
                if not k:
                    continue
                if k not in field_order:
                    field_order.append(k)
                if raw_v is None:
                    # Preserve existing value if omitted/None
                    encrypted.setdefault(k, "")
                    continue
                val_str = str(raw_v)
                if val_str == "" or is_masked_placeholder(val_str):
                    # Preserve existing stored secret unless explicitly cleared via delete_fields
                    encrypted.setdefault(k, "")
                else:
                    encrypted[k] = self._secret_box.encrypt(val_str)

            self._db.upsert(
                conn,
                "secret_profiles",
                ("id",),
                {
                    "id": pid,
                    "name": clean_name,
                    "description": next_desc,
                    "encrypted_fields_json": json.dumps(encrypted, ensure_ascii=False),
                    "field_names_json": json.dumps(field_order, ensure_ascii=False),
                    "created_at": created_at,
                    "updated_at": now,
                },
                update_cols=("name", "description", "encrypted_fields_json", "field_names_json", "updated_at"),
            )
        self._notify_change("secrets", "saved", pid, {"name": clean_name})
        return self.get_secret_profile(pid)

    def delete_secret_profile(self, name_or_id: str) -> dict[str, Any] | None:
        key = str(name_or_id or "").strip()
        t_sec = self._db.t("secret_profiles")
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                f"SELECT id, name FROM {t_sec} WHERE name = ? OR id = ? LIMIT 1",
                (key, key),
            ).fetchone()
            if row is None:
                return None
            conn.execute(f"DELETE FROM {t_sec} WHERE id = ?", (row["id"],))
            deleted = {"id": row["id"], "name": row["name"]}
        self._notify_change("secrets", "deleted", deleted["id"], {"name": deleted["name"]})
        return deleted

    # ── Shared Python Modules (shared_modules) ───────────────────────────────

    @property
    def code_modules_dir(self) -> Path:
        return self.data_dir / "code_modules"

    def materialize_shared_modules(self) -> Path:
        """Materialize shared modules into an immutable content-hash directory `code_modules/rev_<sha256[:12]>/shared/`."""
        root_dir = self.code_modules_dir
        root_dir.mkdir(parents=True, exist_ok=True)

        t_mod = self._db.t("shared_modules")
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT name, code FROM {t_mod} ORDER BY name ASC").fetchall()

        modules_data: list[tuple[str, str]] = []
        for row in rows:
            mod_name = str(row["name"] or "").strip()
            if not mod_name:
                continue
            try:
                validate_shared_module_name(mod_name)
            except ValueError:
                continue
            code_text = str(row["code"] or "")
            if not code_text.endswith("\n"):
                code_text += "\n"
            modules_data.append((mod_name, code_text))

        digest_src = json.dumps(modules_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        rev_name = f"rev_{hashlib.sha256(digest_src).hexdigest()[:12]}"
        rev_dir = root_dir / rev_name
        rev_init = rev_dir / "shared" / "__init__.py"

        if not rev_init.is_file():
            stage_dir = root_dir / f".{rev_name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
            stage_pkg = stage_dir / "shared"
            try:
                stage_pkg.mkdir(parents=True, exist_ok=True)
                (stage_pkg / "__init__.py").write_text('"""Product Hub shared Python modules."""\n', encoding="utf-8")
                for mod_name, code_text in modules_data:
                    (stage_pkg / f"{mod_name}.py").write_text(code_text, encoding="utf-8")
                try:
                    os.replace(stage_dir, rev_dir)
                except OSError:
                    # Another worker materialized the exact same immutable hash concurrently.
                    if not rev_init.is_file():
                        raise
            finally:
                if stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

        # Touch mtime so LRU pruning retains the active revision.
        try:
            os.utime(rev_dir, None)
        except OSError:
            pass

        # Record pointer for legacy `code.script` lookup
        latest_ptr = root_dir / "latest_rev"
        ptr_tmp = root_dir / f".latest_rev.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
        try:
            ptr_tmp.write_text(f"{rev_name}\n", encoding="utf-8")
            os.replace(ptr_tmp, latest_ptr)
        finally:
            ptr_tmp.unlink(missing_ok=True)

        # Prune old unused revision dirs safely (keep active + recent 8 or modified within 120s)
        now_ts = time.time()
        candidates: list[tuple[float, Path]] = []
        for entry in root_dir.iterdir():
            if not entry.is_dir():
                continue
            if entry.name == rev_name:
                continue
            if entry.name.startswith("rev_"):
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, entry))
            elif entry.name.startswith(".rev_") and ".tmp." in entry.name:
                try:
                    if now_ts - entry.stat().st_mtime > 60.0:
                        shutil.rmtree(entry, ignore_errors=True)
                except OSError:
                    pass
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        for mtime, stale_dir in candidates[8:]:
            if now_ts - mtime > 120.0:
                shutil.rmtree(stale_dir, ignore_errors=True)

        return rev_dir

    def _shared_module_references(self, conn: DBConnection) -> dict[str, list[dict[str, str]]]:
        t_rules = self._db.t("rules")
        rows = conn.execute(f"SELECT id, name, flow_kind, workflow_json FROM {t_rules}").fetchall()
        refs: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            try:
                wf = json.loads(row["workflow_json"] or "{}")
            except Exception:
                continue
            if not is_code_flow_workflow(wf):
                continue
            for mod_name in detect_shared_module_references(wf):
                refs.setdefault(mod_name, []).append({"ruleId": str(row["id"]), "ruleName": str(row["name"])})
        return refs

    def list_shared_modules(self) -> list[dict[str, Any]]:
        t_mod = self._db.t("shared_modules")
        with self._lock, closing(self._connect()) as conn:
            refs = self._shared_module_references(conn)
            rows = conn.execute(f"SELECT * FROM {t_mod} ORDER BY name ASC").fetchall()
        return [
            {
                "name": r["name"],
                "description": r["description"] or "",
                "code": r["code"] or "",
                "version": int(r["version"] or 1),
                "referencedBy": refs.get(str(r["name"]), []),
                "createdAt": r["created_at"],
                "updatedAt": r["updated_at"],
            }
            for r in rows
        ]

    def get_shared_module(self, name: str) -> dict[str, Any]:
        clean = validate_shared_module_name(name)
        t_mod = self._db.t("shared_modules")
        with self._lock, closing(self._connect()) as conn:
            refs = self._shared_module_references(conn)
            r = conn.execute(f"SELECT * FROM {t_mod} WHERE name = ?", (clean,)).fetchone()
        if r is None:
            raise KeyError(f"Shared module '{clean}' not found.")
        return {
            "name": r["name"],
            "description": r["description"] or "",
            "code": r["code"] or "",
            "version": int(r["version"] or 1),
            "referencedBy": refs.get(clean, []),
            "createdAt": r["created_at"],
            "updatedAt": r["updated_at"],
        }

    def save_shared_module(
        self,
        name: str,
        *,
        code: str,
        description: str | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        clean_name = validate_shared_module_name(name)
        validate_python_syntax(code, filename=f"shared/{clean_name}.py", require_run_fn=False)
        now = utc_now_iso()
        t_mod = self._db.t("shared_modules")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            existing = conn.execute(f"SELECT * FROM {t_mod} WHERE name = ?", (clean_name,)).fetchone()
            if existing is not None:
                cur_ver = int(existing["version"] or 1)
                if expected_version is not None and cur_ver != expected_version:
                    raise RuleVersionConflictError(clean_name, cur_ver, expected_version)
                next_ver = cur_ver + 1
                next_desc = str(existing["description"] or "") if description is None else str(description).strip()
                created_at = str(existing["created_at"])
            else:
                if expected_version is not None and expected_version != 0:
                    raise RuleVersionConflictError(clean_name, 0, expected_version)
                next_ver = 1
                next_desc = str(description or "").strip()
                created_at = now
            self._db.upsert(
                conn,
                "shared_modules",
                ("name",),
                {
                    "name": clean_name,
                    "description": next_desc,
                    "code": code,
                    "version": next_ver,
                    "created_at": created_at,
                    "updated_at": now,
                },
                update_cols=("description", "code", "version", "updated_at"),
            )
        self.materialize_shared_modules()
        self._notify_change("shared_modules", "saved", clean_name, {"version": next_ver})
        return self.get_shared_module(clean_name)

    def delete_shared_module(self, name: str, *, force: bool = False) -> bool:
        clean_name = validate_shared_module_name(name)
        t_mod = self._db.t("shared_modules")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.begin_immediate()
            exists = conn.execute(f"SELECT 1 FROM {t_mod} WHERE name = ?", (clean_name,)).fetchone()
            if exists is None:
                return False
            if not force:
                refs = self._shared_module_references(conn).get(clean_name, [])
                if refs:
                    raise SharedModuleInUseError(clean_name, refs)
            cur = conn.execute(f"DELETE FROM {t_mod} WHERE name = ?", (clean_name,))
            deleted = int(cur.rowcount or 0) > 0
        if deleted:
            self.materialize_shared_modules()
            self._notify_change("shared_modules", "deleted", clean_name)
        return deleted

    # ── Storage Engine Configuration & Migration ─────────────────────────────

    def storage_status(self) -> dict[str, Any]:
        table_counts: dict[str, int] = {}
        with self._lock, closing(self._connect()) as conn:
            for tbl in MIGRATION_TABLES:
                row = conn.execute(f"SELECT count(*) AS cnt FROM {self._db.t(tbl)}").fetchone()
                table_counts[tbl] = int(row["cnt"] or 0) if row else 0
        return {
            "config": mask_storage_config(self._configured_storage),
            "activeEngine": self._db.engine,
            "activeSummary": describe_storage_engine(self._db.config),
            "warning": self.storage_warning,
            "tableCounts": table_counts,
            "dbPath": str(self.db_path) if self._db.engine == "sqlite" else None,
        }

    def reconfigure_storage(
        self,
        new_config: dict[str, Any],
        *,
        migrate_data: bool = True,
    ) -> dict[str, Any]:
        from backend.db_adapter import normalize_storage_config

        table_pks: dict[str, tuple[str, ...]] = {
            "schema_meta": ("meta_key",),
            "runtime_profiles": ("id",),
            "rules": ("id",),
            "rule_snapshots": ("id",),
            "task_runs": ("run_id",),
            "desktop_settings": ("key",),
            "desktop_preferences": ("key",),
            "agent_conversations": ("rule_id", "id"),
            "scheduled_jobs": ("id",),
            "missed_schedule_alerts": ("schedule_id",),
            "output_target_profiles": ("id",),
            "emitted_records": ("id",),
            "proxy_profiles": ("id",),
            "secret_profiles": ("id",),
            "shared_modules": ("name",),
        }

        existing = load_storage_config(self.data_dir)
        fallback_pw = (
            existing.get("password", "")
            if new_config.get("engine") == existing.get("engine")
            and new_config.get("host", existing.get("host")) == existing.get("host")
            and new_config.get("username", existing.get("username")) == existing.get("username")
            else ""
        )
        normalized = normalize_storage_config(new_config, fallback_password=fallback_pw)
        DatabaseAdapter.test_connection(normalized, self.data_dir)

        new_adapter = DatabaseAdapter(self.data_dir, normalized)
        self._ensure_schema_on(new_adapter, seed_if_empty=not migrate_data)

        migrated_counts: dict[str, int] = {}
        with self._lock:
            if migrate_data:
                with closing(self._connect()) as src_conn, closing(new_adapter.connect()) as dst_conn:
                    with dst_conn:
                        for tbl in MIGRATION_TABLES:
                            pks = table_pks[tbl]
                            src_tbl = self._db.t(tbl)
                            rows = src_conn.execute(f"SELECT * FROM {src_tbl}").fetchall()
                            count = 0
                            for r in rows:
                                cols = list(r.keys())
                                payload = {c: r[c] for c in cols}
                                new_adapter.upsert(dst_conn, tbl, pks, payload)
                                count += 1
                            migrated_counts[tbl] = count

            saved = save_storage_config(self.data_dir, normalized)
            self._configured_storage = dict(saved)
            self._db = DatabaseAdapter(self.data_dir, saved)
            self.db_path = self._db.db_path
            self.storage_warning = None
            self._emitted_summary_cache = None

        status = self.storage_status()
        status["migratedCounts"] = migrated_counts
        return status
