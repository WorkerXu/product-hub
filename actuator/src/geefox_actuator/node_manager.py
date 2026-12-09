"""Local Node Manager state store, encrypted multi-profile config, and availability engine."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

import httpx

from geefox_actuator.browser.profile_vault import CloakProfileVault
from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.protocol import load_node_specs


# ---------------------------------------------------------------------------
# Secret protection helpers (Windows DPAPI + local authenticated stream fallback)
# ---------------------------------------------------------------------------


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    try:
        crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf = ctypes.create_string_buffer(plaintext, len(plaintext))
        in_blob = _DataBlob(len(plaintext), buf)
        out_blob = _DataBlob()
        # CRYPTPROTECT_UI_FORBIDDEN = 0x1
        if not crypt32.CryptProtectData(ctypes.byref(in_blob), "GeeFoxNodeSecret", None, None, None, 0x1, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _dpapi_unprotect(ciphertext: bytes) -> bytes | None:
    if sys.platform != "win32":
        return None
    try:
        crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
        in_blob = _DataBlob(len(ciphertext), buf)
        out_blob = _DataBlob()
        if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return None


def _xor_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


# ---------------------------------------------------------------------------
# Built-in Packages & Configuration Schemas
# ---------------------------------------------------------------------------


BUILTIN_PACKAGES: list[dict[str, Any]] = [
    {
        "id": "builtin.core",
        "name": "基础节点包",
        "description": "GeeFox 内置核心节点套件：包含浏览器控制、智能点击、结构化提取、分支循环、异常捕获、人工介入、文本正则与集合运算。",
        "version": "1.0.0",
        "source": "builtin",
        "author": "GeeFox",
        "icon": "Blocks",
        "themeColor": "#4f7cff",
        "removable": False,
        "lockEnabled": True,
        "requiresConfig": False,
        "configScope": "none",
        "configTargetId": None,
        "defaultEnabled": True,
        "formatVersion": 2,
        "permissions": [],
        "registryMeta": None,
    },
    {
        "id": "builtin.network",
        "name": "网络与通知节点包",
        "description": "脱离浏览器直连 HTTP API（支持继承会话 Cookie 与上传产物），以及飞书 / 钉钉 / 企业微信 / Webhook / 邮件消息通知。",
        "version": "1.0.0",
        "source": "builtin_extension",
        "author": "GeeFox",
        "icon": "Send",
        "themeColor": "#0ea5e9",
        "removable": False,
        "lockEnabled": False,
        "requiresConfig": False,
        "configScope": "node",
        "configTargetId": None,
        "defaultEnabled": True,
        "formatVersion": 2,
        "permissions": ["network"],
        "registryMeta": None,
    },
    {
        "id": "builtin.cache",
        "name": "缓存数据库节点包",
        "description": "支持 Redis / Valkey / Memcached 与内置本地 SQLite TTL 缓存，提供批量增量去重 (filterNew)、并发占位与过期时间控制。",
        "version": "1.0.0",
        "source": "builtin_extension",
        "author": "GeeFox",
        "icon": "DatabaseZap",
        "themeColor": "#f59e0b",
        "removable": False,
        "lockEnabled": False,
        "requiresConfig": True,
        "configScope": "package",
        "configTargetId": "builtin.cache",
        "defaultEnabled": True,
        "formatVersion": 2,
        "permissions": ["network", "filesystem"],
        "registryMeta": None,
    },
    {
        "id": "builtin.ai_doc",
        "name": "AI 与文档解析节点包",
        "description": "支持 PDF / Excel / Word / HTML / RSS 零浏览器解析、大模型文本与多模态推理，以及通用文档 OCR HTTP 接口识别。",
        "version": "1.0.0",
        "source": "builtin_extension",
        "author": "GeeFox",
        "icon": "BrainCircuit",
        "themeColor": "#8b5cf6",
        "removable": False,
        "lockEnabled": False,
        "requiresConfig": False,
        "configScope": "node",
        "configTargetId": None,
        "defaultEnabled": True,
        "formatVersion": 2,
        "permissions": ["network"],
        "registryMeta": None,
    },
    {
        "id": "builtin.storage_system",
        "name": "文件、数据库与系统节点包",
        "description": "目录作用域安全读写本地文件、SQLite / PostgreSQL / MySQL 增量入库，以及高敏授权后的受控本地命令行执行。",
        "version": "1.0.0",
        "source": "builtin_extension",
        "author": "GeeFox",
        "icon": "HardDrive",
        "themeColor": "#ec4899",
        "removable": False,
        "lockEnabled": False,
        "requiresConfig": False,
        "configScope": "node",
        "configTargetId": None,
        "defaultEnabled": False,
        "formatVersion": 2,
        "permissions": ["filesystem", "network", "subprocess"],
        "registryMeta": None,
    },
    {
        "id": "builtin.cloakbrowser",
        "name": "CloakBrowser 深度指纹扩展包",
        "description": "深度集成开源 CloakBrowser C++ 指纹对抗、IPGEO/WebRTC 对齐、轻量化命名档案库 (Profile Vault) 及环境自检探针（需先安装并手动切换至 CloakBrowser 引擎）。",
        "version": "1.0.0",
        "source": "builtin_extension",
        "author": "GeeFox",
        "icon": "ShieldCheck",
        "themeColor": "#10b981",
        "removable": False,
        "lockEnabled": False,
        "requiresConfig": False,
        "configScope": "package",
        "configTargetId": "builtin.cloakbrowser",
        "defaultEnabled": False,
        "requiredRuntimeKind": "cloakbrowser",
        "formatVersion": 2,
        "permissions": ["browser", "network", "filesystem"],
        "registryMeta": None,
    },
]

BUILTIN_PACKAGE_MAP: dict[str, dict[str, Any]] = {pkg["id"]: pkg for pkg in BUILTIN_PACKAGES}

# Mapping from built-in nodeType -> (packageId, requiresConfig, configScope, configTargetId)
NODE_PACKAGE_BINDINGS: dict[str, tuple[str, bool, str, str | None]] = {
    "net.http_request": ("builtin.network", False, "node", "net.http_request"),
    "net.notify": ("builtin.network", True, "node", "net.notify"),
    "io.cache": ("builtin.cache", True, "package", "builtin.cache"),
    "doc.parse": ("builtin.ai_doc", False, "node", None),
    "ai.llm": ("builtin.ai_doc", True, "node", "ai.llm"),
    "doc.ocr": ("builtin.ai_doc", True, "node", "doc.ocr"),
    "product.extract_and_group": ("builtin.ai_doc", False, "node", None),
    "io.file": ("builtin.storage_system", True, "node", "io.file"),
    "io.database": ("builtin.storage_system", True, "node", "io.database"),
    "system.shell": ("builtin.storage_system", True, "node", "system.shell"),
    "cloak.identity_switch": ("builtin.cloakbrowser", False, "package", "builtin.cloakbrowser"),
    "cloak.fingerprint_probe": ("builtin.cloakbrowser", False, "package", "builtin.cloakbrowser"),
    "cloak.profile_scope": ("builtin.cloakbrowser", False, "package", "builtin.cloakbrowser"),
    "cloak.swarm_pool": ("builtin.cloakbrowser", False, "package", "builtin.cloakbrowser"),
    "cloak.human_action": ("builtin.cloakbrowser", False, "package", "builtin.cloakbrowser"),
}


CONFIG_SCHEMAS: dict[str, dict[str, Any]] = {
    "builtin.cache": {
        "targetId": "builtin.cache",
        "title": "缓存数据库连接配置 (Redis / 本地 SQLite)",
        "description": "可配置多套缓存（例如一套内置本地 SQLite 缓存 + 一套公司共享 Redis），并设其中一套为默认；所有 io.cache 节点自动继承默认配置，也可按节点单独切换。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "driver",
                "label": "缓存驱动类型",
                "kind": "select",
                "required": True,
                "default": "sqlite_local",
                "options": [
                    {"label": "内置本地 SQLite 持久化 TTL 缓存（免外部部署）", "value": "sqlite_local"},
                    {"label": "Redis / Valkey / Dragonfly（支持分布式去重）", "value": "redis"},
                    {"label": "Memcached（轻量内存缓存）", "value": "memcached"},
                ],
            },
            {
                "key": "dbName",
                "label": "本地缓存库文件名",
                "kind": "string",
                "required": True,
                "default": "cache.db",
                "placeholder": "cache.db",
                "showWhen": {"driver": ["sqlite_local"]},
            },
            {
                "key": "maxEntries",
                "label": "本地缓存最大条数上限",
                "kind": "number",
                "default": 100000,
                "showWhen": {"driver": ["sqlite_local"]},
            },
            {
                "key": "connectionUrl",
                "label": "Redis 连接 URL (可选，填写则优先覆盖下方主机参数)",
                "kind": "string",
                "placeholder": "redis://:password@127.0.0.1:6379/0",
                "showWhen": {"driver": ["redis"]},
            },
            {
                "key": "host",
                "label": "主机地址",
                "kind": "string",
                "required": True,
                "default": "127.0.0.1",
                "showWhen": {"driver": ["redis", "memcached"]},
            },
            {
                "key": "port",
                "label": "端口 (Redis 默认 6379 / Memcached 默认 11211)",
                "kind": "number",
                "default": 6379,
                "showWhen": {"driver": ["redis", "memcached"]},
            },
            {
                "key": "db",
                "label": "数据库编号 (DB)",
                "kind": "number",
                "default": 0,
                "showWhen": {"driver": ["redis"]},
            },
            {
                "key": "username",
                "label": "用户名 (Redis 6+ ACL 可选)",
                "kind": "string",
                "default": "",
                "showWhen": {"driver": ["redis"]},
            },
            {
                "key": "password",
                "label": "访问密码 (本地加密存储，可选)",
                "kind": "secret",
                "default": "",
                "showWhen": {"driver": ["redis"]},
            },
            {
                "key": "tls",
                "label": "启用 TLS 加密连接 (rediss)",
                "kind": "boolean",
                "default": False,
                "showWhen": {"driver": ["redis"]},
            },
            {
                "key": "keyPrefix",
                "label": "全局 Key 前缀",
                "kind": "string",
                "default": "geefox",
            },
            {
                "key": "defaultTtlSeconds",
                "label": "默认过期时间 (秒，604800=7天，0=永不过期)",
                "kind": "number",
                "default": 604800,
            },
        ],
    },
    "net.http_request": {
        "targetId": "net.http_request",
        "title": "HTTP 服务与鉴权配置（可选）",
        "description": "为常用 API 域名预存 Base URL、Bearer Token / API Key 鉴权与默认请求头；不配置也可直接使用完整 URL。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {"key": "baseUrl", "label": "默认 Base URL", "kind": "string", "placeholder": "https://api.example.com"},
            {
                "key": "authType",
                "label": "鉴权方式",
                "kind": "select",
                "default": "none",
                "options": [
                    {"label": "无自动鉴权", "value": "none"},
                    {"label": "Bearer Token", "value": "bearer"},
                    {"label": "自定义 Header API Key", "value": "header"},
                    {"label": "Basic Auth", "value": "basic"},
                ],
            },
            {
                "key": "authHeaderName",
                "label": "鉴权 Header 名称",
                "kind": "string",
                "default": "X-API-Key",
                "showWhen": {"authType": ["header"]},
            },
            {
                "key": "apiKey",
                "label": "API Key / Token (加密存储)",
                "kind": "secret",
                "default": "",
                "showWhen": {"authType": ["bearer", "header"]},
            },
            {"key": "username", "label": "用户名", "kind": "string", "showWhen": {"authType": ["basic"]}},
            {"key": "password", "label": "密码 (加密存储)", "kind": "secret", "showWhen": {"authType": ["basic"]}},
            {"key": "defaultHeaders", "label": "默认请求头", "kind": "kv", "default": []},
        ],
    },
    "net.notify": {
        "targetId": "net.notify",
        "title": "消息通知通道配置",
        "description": "配置飞书 / 钉钉 / 企业微信机器人、通用 Webhook 或 SMTP 邮件服务器。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "provider",
                "label": "通道类型",
                "kind": "select",
                "required": True,
                "default": "feishu",
                "options": [
                    {"label": "飞书自定义机器人 (Feishu)", "value": "feishu"},
                    {"label": "钉钉自定义机器人 (DingTalk)", "value": "dingtalk"},
                    {"label": "企业微信机器人 (WeCom)", "value": "wecom"},
                    {"label": "通用 JSON Webhook", "value": "webhook"},
                    {"label": "SMTP 电子邮件", "value": "smtp"},
                ],
            },
            {
                "key": "webhookUrl",
                "label": "Webhook URL",
                "kind": "string",
                "required": True,
                "placeholder": "https://open.feishu.cn/open-apis/bot/v2/hook/...",
                "showWhen": {"provider": ["feishu", "dingtalk", "wecom", "webhook"]},
            },
            {
                "key": "webhookSecret",
                "label": "加签密钥 Secret (可选)",
                "kind": "secret",
                "default": "",
                "showWhen": {"provider": ["feishu", "dingtalk"]},
            },
            {"key": "smtpHost", "label": "SMTP 主机", "kind": "string", "required": True, "placeholder": "smtp.qq.com", "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpPort", "label": "SMTP 端口", "kind": "number", "required": True, "default": 465, "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpUser", "label": "发件账号用户名", "kind": "string", "required": True, "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpPassword", "label": "邮箱授权码 / 密码 (加密存储)", "kind": "secret", "required": True, "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpFrom", "label": "发件人地址 (留空同用户名)", "kind": "string", "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpTo", "label": "默认收件人 (多个逗号分隔)", "kind": "string", "required": True, "showWhen": {"provider": ["smtp"]}},
            {"key": "smtpUseTls", "label": "使用 SSL/TLS", "kind": "boolean", "default": True, "showWhen": {"provider": ["smtp"]}},
        ],
    },
    "ai.llm": {
        "targetId": "ai.llm",
        "title": "大模型服务配置",
        "description": "可一键复用右上角桌面/Agent 全局模型设置，或配置专用的低成本高速模型（如 gpt-4o-mini / deepseek-chat）。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "mode",
                "label": "配置来源",
                "kind": "select",
                "required": True,
                "default": "reuse_agent",
                "options": [
                    {"label": "复用桌面 Agent 已配置大模型", "value": "reuse_agent"},
                    {"label": "独立 OpenAI-Compatible 模型配置", "value": "custom"},
                ],
            },
            {
                "key": "baseUrl",
                "label": "API Base URL",
                "kind": "string",
                "required": True,
                "default": "https://api.openai.com/v1",
                "showWhen": {"mode": ["custom"]},
            },
            {
                "key": "apiKey",
                "label": "API Key (加密存储)",
                "kind": "secret",
                "required": True,
                "default": "",
                "showWhen": {"mode": ["custom"]},
            },
            {
                "key": "model",
                "label": "默认模型名称",
                "kind": "string",
                "required": True,
                "default": "gpt-4o-mini",
                "showWhen": {"mode": ["custom"]},
            },
            {"key": "defaultTemperature", "label": "默认 Temperature (0-2)", "kind": "number", "default": 0.2},
        ],
    },
    "doc.ocr": {
        "targetId": "doc.ocr",
        "title": "通用文档 OCR 接口配置",
        "description": "面向单据、发票、PDF 扫描件与图表截图。通过标准参数映射兼容自建 PaddleOCR/RapidOCR 服务或云厂商 OCR HTTP API。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "endpointUrl",
                "label": "OCR 接口 URL",
                "kind": "string",
                "required": True,
                "placeholder": "http://127.0.0.1:8866/predict/ocr_system",
            },
            {
                "key": "method",
                "label": "HTTP 方法",
                "kind": "select",
                "default": "POST",
                "options": [
                    {"label": "POST", "value": "POST"},
                    {"label": "PUT", "value": "PUT"},
                ],
            },
            {
                "key": "authType",
                "label": "接口鉴权方式",
                "kind": "select",
                "default": "none",
                "options": [
                    {"label": "无鉴权", "value": "none"},
                    {"label": "Bearer Token", "value": "bearer"},
                    {"label": "自定义 Header", "value": "header"},
                    {"label": "URL Query 参数", "value": "query"},
                ],
            },
            {
                "key": "authHeaderName",
                "label": "鉴权字段名 (Header 或 Query)",
                "kind": "string",
                "default": "Authorization",
                "showWhen": {"authType": ["header", "query"]},
            },
            {
                "key": "apiKey",
                "label": "API Key / Token (加密存储)",
                "kind": "secret",
                "default": "",
                "showWhen": {"authType": ["bearer", "header", "query"]},
            },
            {"key": "extraHeaders", "label": "附加请求头", "kind": "kv", "default": []},
            {
                "key": "payloadMode",
                "label": "图片传参格式",
                "kind": "select",
                "default": "json_base64",
                "options": [
                    {"label": "JSON 传 Base64 图片字段", "value": "json_base64"},
                    {"label": "Multipart Form 文件上传", "value": "multipart_file"},
                ],
            },
            {
                "key": "imageFieldName",
                "label": "图片参数字段名",
                "kind": "string",
                "required": True,
                "default": "image",
            },
            {
                "key": "includeDataUriPrefix",
                "label": "Base64 带 data:image/png;base64, 前缀",
                "kind": "boolean",
                "default": False,
                "showWhen": {"payloadMode": ["json_base64"]},
            },
            {
                "key": "staticBodyJson",
                "label": "固定附加请求参数 (JSON 对象)",
                "kind": "json",
                "default": "{}",
            },
            {
                "key": "textJmespath",
                "label": "提取总文本的 JMESPath (留空自动兼容常见返回结构)",
                "kind": "string",
                "default": "",
                "placeholder": "data.text 或 join('\\n', results[*].text)",
            },
            {
                "key": "linesJmespath",
                "label": "提取识别行数组的 JMESPath (可选)",
                "kind": "string",
                "default": "",
                "placeholder": "results[*] 或 words_result[*]",
            },
        ],
    },
    "io.file": {
        "targetId": "io.file",
        "title": "本地文件授权目录配置",
        "description": "出于安全限制，io.file 严格只允许读写所配置的授权根目录及其子目录，严禁越界访问。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "rootDir",
                "label": "授权根目录绝对路径",
                "kind": "string",
                "required": True,
                "placeholder": "D:/geefox-workspace",
            },
            {
                "key": "allowWrite",
                "label": "允许写入、追加与导出文件到此目录",
                "kind": "boolean",
                "default": True,
            },
        ],
    },
    "io.database": {
        "targetId": "io.database",
        "title": "SQL 数据库连接配置",
        "description": "支持零依赖本地 SQLite，或连接外部 PostgreSQL / MySQL 执行参数化查询与批量 Upsert。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "driver",
                "label": "数据库类型",
                "kind": "select",
                "required": True,
                "default": "sqlite",
                "options": [
                    {"label": "SQLite (内置本地库)", "value": "sqlite"},
                    {"label": "PostgreSQL", "value": "postgresql"},
                    {"label": "MySQL / MariaDB", "value": "mysql"},
                ],
            },
            {
                "key": "sqlitePath",
                "label": "SQLite 文件名或路径",
                "kind": "string",
                "required": True,
                "default": "geefox_data.db",
                "showWhen": {"driver": ["sqlite"]},
            },
            {"key": "host", "label": "主机地址", "kind": "string", "required": True, "default": "127.0.0.1", "showWhen": {"driver": ["postgresql", "mysql"]}},
            {"key": "port", "label": "端口 (PG 5432 / MySQL 3306)", "kind": "number", "default": 5432, "showWhen": {"driver": ["postgresql", "mysql"]}},
            {"key": "database", "label": "数据库名", "kind": "string", "required": True, "showWhen": {"driver": ["postgresql", "mysql"]}},
            {"key": "username", "label": "用户名", "kind": "string", "required": True, "showWhen": {"driver": ["postgresql", "mysql"]}},
            {"key": "password", "label": "密码 (加密存储)", "kind": "secret", "default": "", "showWhen": {"driver": ["postgresql", "mysql"]}},
        ],
    },
    "system.shell": {
        "targetId": "system.shell",
        "title": "受控本地命令安全配置",
        "description": "高敏能力默认禁用。开启前须明确勾选风险确认并设定允许执行的可执行文件名白名单（禁止任意 shell 注入）。",
        "supportsProfiles": True,
        "allowNodeOverride": True,
        "testable": True,
        "fields": [
            {
                "key": "confirmRisk",
                "label": "我已知晓本机命令行执行风险并授权启用",
                "kind": "boolean",
                "required": True,
                "default": False,
            },
            {
                "key": "allowedCommands",
                "label": "允许命令白名单 (多个用逗号分隔)",
                "kind": "string",
                "required": True,
                "placeholder": "ffmpeg, ffprobe, python",
            },
            {"key": "defaultCwd", "label": "默认工作目录 (可选)", "kind": "string", "default": ""},
            {"key": "maxTimeoutSeconds", "label": "单次执行超时上限 (秒)", "kind": "number", "default": 30},
        ],
    },
    "builtin.cloakbrowser": {
        "targetId": "builtin.cloakbrowser",
        "title": "CloakBrowser 深度指纹与并发全局配置",
        "description": "配置扩展包单任务并发实例上限（默认 4，最高 16）、默认 IPGEO/WebRTC 策略及本地命名指纹档案库存储路径。",
        "supportsProfiles": True,
        "allowNodeOverride": False,
        "testable": True,
        "fields": [
            {
                "key": "maxConcurrentInstances",
                "label": "单任务并发实例上限 (默认 4，最高 16)",
                "kind": "number",
                "required": True,
                "default": 4,
            },
            {
                "key": "defaultGeoipMode",
                "label": "默认 IPGEO 对齐策略",
                "kind": "select",
                "default": "auto",
                "options": [
                    {"label": "自动按出口 IP 对齐时区与语言", "value": "auto"},
                    {"label": "关闭自动对齐", "value": "off"},
                ],
            },
            {
                "key": "defaultWebrtcMode",
                "label": "默认 WebRTC 防泄露策略",
                "kind": "select",
                "default": "align_proxy",
                "options": [
                    {"label": "自动对齐出口 IP 防泄露", "value": "align_proxy"},
                    {"label": "使用浏览器默认策略", "value": "default"},
                ],
            },
            {
                "key": "defaultViewportMode",
                "label": "默认视口伪装策略",
                "kind": "select",
                "default": "native",
                "options": [
                    {"label": "Cloak 原生视口（防穿帮）", "value": "native"},
                    {"label": "受控固定宽高视口", "value": "custom"},
                ],
            },
            {
                "key": "defaultHumanizePreset",
                "label": "默认拟人交互强度",
                "kind": "select",
                "default": "off",
                "options": [
                    {"label": "关闭 (off)", "value": "off"},
                    {"label": "标准拟人 (default)", "value": "default"},
                    {"label": "高精度慢速 (careful)", "value": "careful"},
                ],
            },
            {
                "key": "profileVaultDir",
                "label": "命名指纹档案库目录 (留空默认使用数据目录下的 cloak-profiles)",
                "kind": "string",
                "default": "",
                "placeholder": "留空默认 <data_dir>/cloak-profiles",
            },
            {
                "key": "autoCleanupEphemeral",
                "label": "作用域结束后自动清理临时隔离目录",
                "kind": "boolean",
                "default": True,
            },
        ],
    },
}


def _field_visible(field: dict[str, Any], values: dict[str, Any]) -> bool:
    show_when = field.get("showWhen")
    if not isinstance(show_when, dict) or not show_when:
        return True
    for dep_key, allowed in show_when.items():
        if str(values.get(dep_key, "")) not in [str(x) for x in allowed]:
            return False
    return True


_MASKED_PLACEHOLDER_RE = re.compile(r"^(\*{3,}|•{4,}.{0,2}|.{1,4}••••.{1,4})$")


def _is_masked_placeholder(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s:
        return False
    if s.endswith("(需重填)"):
        return True
    return bool(_MASKED_PLACEHOLDER_RE.fullmatch(s))


def _secret_mask(plaintext: str) -> str:
    s = str(plaintext or "").strip()
    if not s:
        return ""
    if len(s) < 12:
        return "••••"
    return f"••••{s[-2:]}"


class NodeManagerStore:
    """Persistent state + encrypted profile store + live availability evaluator."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.state_file = self.root / "state.json"
        self.key_file = self.root / ".local_key"
        self._state: dict[str, Any] = self._load_state()
        self._custom_schemas: dict[str, dict[str, Any]] = {}
        self._custom_packages: dict[str, dict[str, Any]] = {}
        self._custom_node_bindings: dict[str, tuple[str, bool, str, str | None]] = {}
        self._custom_probes: dict[str, tuple[Any, Any]] = {}
        self._runtime_status_provider: Callable[[], dict[str, Any]] | None = None

    def set_runtime_status_provider(self, provider: Callable[[], dict[str, Any]] | None) -> None:
        self._runtime_status_provider = provider

    @staticmethod
    def _detect_default_cloakbrowser_installed() -> bool:
        override = os.getenv("GEEFOX_CLOAKBROWSER_INSTALLED")
        if override is not None and override.strip() != "":
            return override.strip().lower() in ("1", "true", "yes", "on")
        home = Path.home()
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        exe_names = ("chrome.exe", "chromium.exe", "cloakbrowser.exe") if sys.platform == "win32" else ("chrome", "chromium", "cloakbrowser")
        if sys.platform == "darwin":
            exe_names += ("Chromium.app/Contents/MacOS/Chromium",)
        env_bin = os.environ.get("GEEFOX_CLOAKBROWSER_PATH") or os.environ.get("CLOAKBROWSER_BINARY_PATH")
        if env_bin and Path(env_bin).expanduser().is_file():
            return True
        cloak_dirs = [
            home / ".cloakbrowser",
            home / ".cache" / "cloakbrowser",
            local_app / "cloakbrowser",
            home / ".geefox-desktop" / "browsers" / "cloakbrowser",
        ]
        cache_dir = os.environ.get("CLOAKBROWSER_CACHE_DIR")
        if cache_dir:
            cloak_dirs.insert(0, Path(cache_dir))
        for base in cloak_dirs:
            for name in exe_names:
                if (base / name).is_file():
                    return True
            try:
                for child in base.iterdir():
                    if (
                        child.is_dir()
                        and not child.name.startswith(".")
                        and ".partial-" not in child.name
                        and ".stale-" not in child.name
                        and not child.name.lower().endswith("-pro")
                    ):
                        for name in exe_names:
                            if (child / name).is_file() or (child / "bin" / name).is_file():
                                return True
            except OSError:
                continue
        return False

    def get_runtime_status(self) -> dict[str, Any]:
        if self._runtime_status_provider is not None:
            raw = self._runtime_status_provider() or {}
            return {
                "cloakbrowserInstalled": bool(raw.get("cloakbrowserInstalled")),
                "cloakbrowserActive": bool(raw.get("cloakbrowserActive")),
                "activeRuntimeId": raw.get("activeRuntimeId"),
                "activeRuntimeName": raw.get("activeRuntimeName"),
            }
        installed = self._detect_default_cloakbrowser_installed()
        return {
            "cloakbrowserInstalled": installed,
            "cloakbrowserActive": installed,
            "activeRuntimeId": "rt_cloakbrowser" if installed else None,
            "activeRuntimeName": "CloakBrowser" if installed else None,
        }

    @property
    def vault_base_dir(self) -> Path:
        return self.root.parent.parent if self.root.parent.name == "artifacts" else self.root.parent

    def get_cloak_settings(self) -> dict[str, Any]:
        schema = CONFIG_SCHEMAS["builtin.cloakbrowser"]
        settings: dict[str, Any] = {
            f["key"]: deepcopy(f["default"])
            for f in schema.get("fields", [])
            if "default" in f
        }
        profiles = self._raw_profiles("builtin.cloakbrowser")
        if profiles:
            selected = next((p for p in profiles if p.get("isDefault")), profiles[0])
            vals = self._decrypt_profile_values("builtin.cloakbrowser", selected)
            for k, v in vals.items():
                if v is not None:
                    settings[k] = v
        try:
            cap = int(settings.get("maxConcurrentInstances") or 4)
        except (TypeError, ValueError):
            cap = 4
        settings["maxConcurrentInstances"] = max(1, min(16, cap))
        return settings

    def get_cloak_vault(self) -> CloakProfileVault:
        settings = self.get_cloak_settings()
        raw_dir = str(settings.get("profileVaultDir") or "").strip()
        if raw_dir:
            p = Path(raw_dir).expanduser()
            vault_dir = p if p.is_absolute() else (self.vault_base_dir / p)
        else:
            vault_dir = self.vault_base_dir / "cloak-profiles"
        return CloakProfileVault(vault_dir)

    def get_config_schema(self, target_id: str | None) -> dict[str, Any] | None:
        if not target_id:
            return None
        return CONFIG_SCHEMAS.get(target_id) or self._custom_schemas.get(target_id)

    @staticmethod
    def _schema_to_dict(target_id: str, schema_obj: Any, *, force_testable: bool = False) -> dict[str, Any]:
        fields = [f.model_dump(mode="json") for f in schema_obj.fields]
        return {
            "targetId": target_id,
            "title": schema_obj.title,
            "description": schema_obj.description,
            "supportsProfiles": bool(schema_obj.supportsProfiles),
            "allowNodeOverride": bool(schema_obj.allowNodeOverride),
            "testable": bool(schema_obj.testable or force_testable),
            "fields": fields,
        }

    def sync_custom_packages(self, bundles: dict[str, Any] | None, custom_packages: dict[str, Any] | None = None) -> None:
        schemas: dict[str, dict[str, Any]] = {}
        pkgs: dict[str, dict[str, Any]] = {}
        bindings: dict[str, tuple[str, bool, str, str | None]] = {}
        probes: dict[str, tuple[Any, Any]] = {}

        if bundles:
            grouped: dict[str, list[Any]] = {}
            for bundle in bundles.values():
                grouped.setdefault(bundle.manifest.id, []).append(bundle)
            for bundle_id, versions in grouped.items():
                versions_sorted = sorted(
                    versions,
                    key=lambda b: tuple(int(x) for x in b.manifest.version.split(".")),
                    reverse=True,
                )
                latest = versions_sorted[0]
                pkg_schema = latest.manifest.packageConfigSchema
                pkg_has_fields = bool(pkg_schema and pkg_schema.fields)
                pkg_req_cfg = bool(pkg_has_fields and any(f.required for f in pkg_schema.fields))
                has_py_test = any(n.pythonHandler is not None for n in latest.nodes)
                if pkg_has_fields and pkg_schema is not None:
                    schemas[bundle_id] = self._schema_to_dict(
                        bundle_id,
                        pkg_schema,
                        force_testable=bool(pkg_schema.testProbe or has_py_test),
                    )
                    probes[bundle_id] = (latest, None)

                all_nodes_req_cfg = True
                for b in versions_sorted:
                    for node_def in b.nodes:
                        nt = f"{node_def.id}@{b.manifest.version}"
                        if pkg_has_fields:
                            binding = (bundle_id, pkg_req_cfg, "package", bundle_id)
                        elif node_def.configSchema and node_def.configSchema.fields:
                            target_id = node_def.id
                            if b is latest:
                                schemas[target_id] = self._schema_to_dict(
                                    target_id,
                                    node_def.configSchema,
                                    force_testable=bool(node_def.configSchema.testProbe or node_def.pythonHandler),
                                )
                                probes[target_id] = (b, node_def)
                            node_req_cfg = any(f.required for f in node_def.configSchema.fields)
                            binding = (bundle_id, node_req_cfg, "node", target_id)
                        else:
                            binding = (bundle_id, False, "node", None)
                        if not binding[1]:
                            all_nodes_req_cfg = False
                        bindings[nt] = binding
                        bindings.setdefault(node_def.id, binding)

                pkgs[bundle_id] = {
                    "id": bundle_id,
                    "name": latest.manifest.name,
                    "requiresConfig": pkg_req_cfg,
                    "configScope": "package" if pkg_has_fields else "node",
                    "configTargetId": bundle_id if pkg_has_fields else None,
                    "defaultEnabled": not pkg_req_cfg and not (all_nodes_req_cfg and any(n.configSchema for n in latest.nodes)),
                }

        self._custom_schemas = schemas
        self._custom_packages = pkgs
        self._custom_node_bindings = bindings
        self._custom_probes = probes

    @property
    def data_dir(self) -> Path:
        # Store artifacts/{node-manager} -> desktop/data is parent.parent
        return self.root.parent.parent

    def _load_or_create_local_key(self) -> bytes:
        self.root.mkdir(parents=True, exist_ok=True)
        if self.key_file.exists():
            raw = self.key_file.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        key = secrets.token_bytes(32)
        self.key_file.write_bytes(key)
        return key

    def _protect_secret(self, plaintext: str) -> str:
        raw = plaintext.encode("utf-8")
        dpapi = _dpapi_protect(raw)
        if dpapi is not None:
            return f"enc:dpapi:{dpapi.hex()}"
        key = self._load_or_create_local_key()
        nonce = secrets.token_bytes(16)
        enc = bytes(a ^ b for a, b in zip(raw, _xor_keystream(key, nonce, len(raw))))
        mac = hmac.new(key, nonce + enc, hashlib.sha256).hexdigest()
        return f"enc:local:{nonce.hex()}:{mac}:{enc.hex()}"

    def _unprotect_secret(self, token: str) -> str:
        if not token:
            return ""
        if token.startswith("enc:dpapi:"):
            decoded = _dpapi_unprotect(bytes.fromhex(token[len("enc:dpapi:"):]))
            if decoded is None:
                raise ValueError("无法解密本机 DPAPI 凭据，请在节点管理器重新保存密钥。")
            return decoded.decode("utf-8")
        if token.startswith("enc:local:"):
            parts = token.split(":")
            if len(parts) != 5:
                raise ValueError("本地加密凭据格式损坏，请在节点管理器重新保存。")
            key = self._load_or_create_local_key()
            nonce = bytes.fromhex(parts[2])
            expected_mac = parts[3]
            enc = bytes.fromhex(parts[4])
            actual_mac = hmac.new(key, nonce + enc, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected_mac, actual_mac):
                raise ValueError("本地凭据校验失败，请在节点管理器重新保存。")
            raw = bytes(a ^ b for a, b in zip(enc, _xor_keystream(key, nonce, len(enc))))
            return raw.decode("utf-8")
        return token

    def _load_state(self) -> dict[str, Any]:
        if self.state_file.exists():
            try:
                loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded.setdefault("packageEnabled", {})
                    loaded.setdefault("nodeEnabled", {})
                    loaded.setdefault("profiles", {})
                    return loaded
            except (OSError, ValueError):
                pass
        return {
            "packageEnabled": {"builtin.cache": True},
            "nodeEnabled": {},
            "profiles": {
                "builtin.cache": [
                    {
                        "id": "prof_local_sqlite_default",
                        "name": "内置本地 SQLite 缓存",
                        "isDefault": True,
                        "values": {
                            "driver": "sqlite_local",
                            "dbName": "cache.db",
                            "maxEntries": 100000,
                            "keyPrefix": "geefox",
                            "defaultTtlSeconds": 604800,
                        },
                        "encryptedSecrets": {},
                        "lastTestStatus": "ok",
                        "lastTestedAt": utc_now_iso(),
                        "lastTestError": None,
                        "updatedAt": utc_now_iso(),
                    }
                ]
            },
        }

    def _save_state(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._state, ensure_ascii=False, indent=2)
        with NamedTemporaryFile("w", encoding="utf-8", dir=self.root, delete=False) as tf:
            tmp = Path(tf.name)
            tf.write(payload)
        try:
            os.replace(tmp, self.state_file)
        finally:
            tmp.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Global Agent LLM settings lookup (for ai.llm mode == "reuse_agent")
    # ------------------------------------------------------------------

    def read_agent_llm_settings(self) -> dict[str, Any]:
        candidates: list[Path] = []
        env_path = os.getenv("GEEFOX_AGENT_CONFIG_PATH")
        if env_path:
            candidates.append(Path(env_path))
        candidates.append(self.data_dir / ".geefox-agent-settings.json")
        candidates.append(Path.cwd() / ".geefox-agent-settings.json")
        file_cfg: dict[str, Any] = {}
        for candidate in candidates:
            if candidate.exists():
                try:
                    raw = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        file_cfg = raw
                        break
                except (OSError, ValueError):
                    continue
        return {
            "baseUrl": str(file_cfg.get("baseUrl") or os.getenv("GEEFOX_LLM_BASE_URL", "https://api.openai.com/v1")),
            "apiKey": str(file_cfg.get("apiKey") or os.getenv("GEEFOX_LLM_API_KEY") or os.getenv("OPENAI_API_KEY", "")),
            "model": str(file_cfg.get("model") or os.getenv("GEEFOX_LLM_MODEL", "gpt-4o")),
            "temperature": float(file_cfg.get("temperature") if file_cfg.get("temperature") is not None else os.getenv("GEEFOX_LLM_TEMPERATURE", "0.2")),
        }

    # ------------------------------------------------------------------
    # Profile CRUD + Validation
    # ------------------------------------------------------------------

    def secret_field_keys(self, target_id: str) -> set[str]:
        schema = self.get_config_schema(target_id) or {}
        return {f["key"] for f in schema.get("fields", []) if f.get("kind") == "secret"}

    def _raw_profiles(self, target_id: str) -> list[dict[str, Any]]:
        return list(self._state.get("profiles", {}).get(target_id, []))

    def _decrypt_profile_values(self, target_id: str, raw_profile: dict[str, Any]) -> dict[str, Any]:
        values = deepcopy(raw_profile.get("values") or {})
        schema = self.get_config_schema(target_id) or {}
        for field in schema.get("fields", []):
            key = field["key"]
            if key not in values and "default" in field:
                values[key] = deepcopy(field["default"])
        encrypted = raw_profile.get("encryptedSecrets") or {}
        for s_key, token in encrypted.items():
            if token:
                values[s_key] = self._unprotect_secret(str(token))
        return values

    def validate_profile_values(self, target_id: str, values: dict[str, Any]) -> list[str]:
        schema = self.get_config_schema(target_id)
        if not schema:
            return []
        missing: list[str] = []
        driver = str(values.get("driver") or "")
        for field in schema.get("fields", []):
            if not _field_visible(field, values):
                continue
            key = field["key"]
            if target_id == "builtin.cache" and key == "host" and driver == "redis" and str(values.get("connectionUrl") or "").strip():
                continue
            if not field.get("required"):
                continue
            val = values.get(key)
            if field.get("kind") == "boolean":
                if target_id == "system.shell" and key == "confirmRisk" and val is not True:
                    missing.append(key)
            elif val is None or (isinstance(val, str) and not val.strip()):
                missing.append(key)

        if target_id == "ai.llm" and str(values.get("mode") or "reuse_agent") == "reuse_agent":
            agent_cfg = self.read_agent_llm_settings()
            if not str(agent_cfg.get("apiKey") or "").strip():
                missing.append("agentLlmApiKey")
        if target_id == "builtin.cloakbrowser":
            raw_cap = values.get("maxConcurrentInstances", 4)
            try:
                cap = int(raw_cap)
            except (TypeError, ValueError):
                cap = -1
            if cap < 1 or cap > 16:
                missing.append("maxConcurrentInstances")
        return list(dict.fromkeys(missing))

    def mask_profile(self, target_id: str, raw_profile: dict[str, Any]) -> dict[str, Any]:
        values = deepcopy(raw_profile.get("values") or {})
        encrypted = raw_profile.get("encryptedSecrets") or {}
        schema = self.get_config_schema(target_id) or {}
        for field in schema.get("fields", []):
            if field["key"] not in values and field.get("kind") != "secret" and "default" in field:
                values[field["key"]] = deepcopy(field["default"])
        masked_secrets: dict[str, str] = {}
        configured_secrets: list[str] = []
        decrypted_for_validation = deepcopy(values)
        for s_key in self.secret_field_keys(target_id):
            token = encrypted.get(s_key, "")
            if token:
                configured_secrets.append(s_key)
                try:
                    plain = self._unprotect_secret(str(token))
                    masked_secrets[s_key] = _secret_mask(plain)
                    decrypted_for_validation[s_key] = plain
                except ValueError:
                    masked_secrets[s_key] = "****(需重填)"
            else:
                masked_secrets[s_key] = ""
        missing = self.validate_profile_values(target_id, decrypted_for_validation)
        return {
            "id": raw_profile["id"],
            "name": raw_profile.get("name") or "默认配置",
            "isDefault": bool(raw_profile.get("isDefault")),
            "values": values,
            "configuredSecrets": configured_secrets,
            "maskedSecrets": masked_secrets,
            "valid": len(missing) == 0,
            "missingFields": missing,
            "lastTestStatus": raw_profile.get("lastTestStatus"),
            "lastTestedAt": raw_profile.get("lastTestedAt"),
            "lastTestError": raw_profile.get("lastTestError"),
            "updatedAt": raw_profile.get("updatedAt"),
        }

    def list_masked_profiles(self, target_id: str) -> list[dict[str, Any]]:
        return [self.mask_profile(target_id, p) for p in self._raw_profiles(target_id)]

    def resolve_profile(self, target_id: str, profile_id: str | None = None) -> dict[str, Any]:
        profiles = self._raw_profiles(target_id)
        if not profiles:
            raise ValueError(f"「{target_id}」尚未创建任何连接配置，请在节点管理器中添加配置并启用。")
        selected: dict[str, Any] | None = None
        if profile_id and str(profile_id).strip():
            pid = str(profile_id).strip()
            selected = next((p for p in profiles if p["id"] == pid or p.get("name") == pid), None)
            if selected is None:
                raise ValueError(f"找不到配置「{pid}」，请检查节点选择的配置是否已被删除。")
        else:
            selected = next((p for p in profiles if p.get("isDefault")), profiles[0])
        values = self._decrypt_profile_values(target_id, selected)
        missing = self.validate_profile_values(target_id, values)
        if missing:
            raise ValueError(f"配置「{selected.get('name', selected['id'])}」缺少必填项: {', '.join(missing)}。")
        return {"id": selected["id"], "name": selected.get("name", selected["id"]), "values": values}

    def _merge_profile_draft(
        self,
        target_id: str,
        raw_values: dict[str, Any] | None,
        existing: dict[str, Any] | None,
        clear_secrets: list[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
        """Unified merge of plain values and encrypted/decrypted secrets for both save and test.

        Returns `(plain_values, next_encrypted_secrets, effective_decrypted_values)`.
        - Keys in `clear_secrets` are removed and NOT inherited from `existing`.
        - Empty strings, None, or masked placeholders (`••••` / `••••xx`) preserve any existing secret
          instead of overwriting it with a literal mask string.
        """
        schema = self.get_config_schema(target_id) or {}
        src = dict(raw_values or {})
        secret_keys = self.secret_field_keys(target_id)
        clear_set = {str(k) for k in (clear_secrets or []) if str(k)}
        encrypted = dict(existing.get("encryptedSecrets") or {}) if existing else {}
        plain_values: dict[str, Any] = {}
        effective_values: dict[str, Any] = {}

        for field in schema.get("fields", []):
            key = field["key"]
            raw_val = src.get(key)
            if key in secret_keys:
                if key in clear_set:
                    encrypted.pop(key, None)
                    effective_values[key] = ""
                elif isinstance(raw_val, str) and raw_val.strip() and not _is_masked_placeholder(raw_val):
                    clean_secret = raw_val.strip()
                    encrypted[key] = self._protect_secret(clean_secret)
                    effective_values[key] = clean_secret
                else:
                    token = str(encrypted.get(key) or "")
                    if token:
                        try:
                            effective_values[key] = self._unprotect_secret(token)
                        except ValueError:
                            effective_values[key] = ""
                    else:
                        effective_values[key] = ""
                continue

            if raw_val is not None:
                plain_values[key] = raw_val
            elif existing and key in (existing.get("values") or {}):
                plain_values[key] = deepcopy(existing["values"][key])
            elif "default" in field:
                plain_values[key] = deepcopy(field["default"])
            if key in plain_values:
                effective_values[key] = deepcopy(plain_values[key])

        return plain_values, encrypted, effective_values

    def save_profile(
        self,
        target_id: str,
        profile_id: str | None,
        *,
        name: str,
        values: dict[str, Any],
        is_default: bool = True,
        enable_after_save: bool = False,
        clear_secrets: list[str] | None = None,
        test_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        schema = self.get_config_schema(target_id)
        if schema is None:
            raise ValueError(f"不支持为 {target_id!r} 配置 Profile。")
        profiles = self._raw_profiles(target_id)
        pid = (profile_id or "").strip() or f"prof_{uuid.uuid4().hex[:8]}"
        existing = next((p for p in profiles if p["id"] == pid), None)

        plain_values, encrypted, effective_values = self._merge_profile_draft(
            target_id,
            values,
            existing,
            clear_secrets=clear_secrets,
        )

        if not profiles:
            is_default = True
        if target_id == "builtin.cloakbrowser":
            raw_cap = plain_values.get("maxConcurrentInstances", 4)
            try:
                cap = int(raw_cap)
            except (TypeError, ValueError) as exc:
                raise ValueError("单任务并发实例上限必须为整数（1 到 16）。") from exc
            if cap < 1 or cap > 16:
                raise ValueError("单任务并发实例上限必须在 1 到 16 之间。")
            plain_values["maxConcurrentInstances"] = cap
            effective_values["maxConcurrentInstances"] = cap
        if is_default:
            for item in profiles:
                item["isDefault"] = False

        config_changed = (
            existing is None
            or plain_values != (existing.get("values") or {})
            or encrypted != (existing.get("encryptedSecrets") or {})
            or bool(clear_secrets)
        )
        if test_result is not None:
            last_test_status = test_result.get("status")
            last_tested_at = utc_now_iso()
            last_test_error = test_result.get("error")
        elif config_changed:
            last_test_status = None
            last_tested_at = None
            last_test_error = None
        else:
            last_test_status = existing.get("lastTestStatus") if existing else None
            last_tested_at = existing.get("lastTestedAt") if existing else None
            last_test_error = existing.get("lastTestError") if existing else None

        record: dict[str, Any] = {
            "id": pid,
            "name": name.strip() or "默认配置",
            "isDefault": bool(is_default or (existing and existing.get("isDefault") and not any(p.get("isDefault") and p["id"] != pid for p in profiles))),
            "values": plain_values,
            "encryptedSecrets": encrypted,
            "lastTestStatus": last_test_status,
            "lastTestedAt": last_tested_at,
            "lastTestError": last_test_error,
            "updatedAt": utc_now_iso(),
        }
        if existing is not None:
            profiles = [record if p["id"] == pid else p for p in profiles]
        else:
            profiles.append(record)
        if not any(p.get("isDefault") for p in profiles) and profiles:
            profiles[0]["isDefault"] = True

        self._state.setdefault("profiles", {})[target_id] = profiles

        missing = self.validate_profile_values(target_id, effective_values)
        if enable_after_save:
            if missing:
                self._save_state()
                raise ValueError(f"配置已保存，但仍缺少必填项 ({', '.join(missing)})，尚不能启用。")
            pkg_meta = BUILTIN_PACKAGE_MAP.get(target_id)
            if pkg_meta and pkg_meta.get("requiredRuntimeKind") == "cloakbrowser":
                if not self.get_runtime_status().get("cloakbrowserInstalled"):
                    self._save_state()
                    raise ValueError("配置已保存，但尚未安装开源 CloakBrowser 引擎，请前往「运行环境 -> CloakBrowser」安装后再启用此扩展包。")
            if target_id in BUILTIN_PACKAGE_MAP or target_id in self._custom_packages:
                self._state["packageEnabled"][target_id] = True
            else:
                self._state["nodeEnabled"][self._node_state_key(target_id)] = True
                pkg_id = self.node_package_id(target_id)
                if pkg_id and pkg_id != "builtin.core":
                    self._state["packageEnabled"][pkg_id] = True

        self._save_state()
        return self.mask_profile(target_id, record)

    def delete_profile(self, target_id: str, profile_id: str) -> None:
        profiles = [p for p in self._raw_profiles(target_id) if p["id"] != profile_id]
        if profiles and not any(p.get("isDefault") for p in profiles):
            profiles[0]["isDefault"] = True
        if profiles:
            self._state.setdefault("profiles", {})[target_id] = profiles
        else:
            self._state.get("profiles", {}).pop(target_id, None)

        has_valid = any(
            not self.validate_profile_values(target_id, self._decrypt_profile_values(target_id, p))
            for p in profiles
        )
        if not has_valid:
            if target_id in BUILTIN_PACKAGE_MAP and BUILTIN_PACKAGE_MAP[target_id].get("requiresConfig"):
                self._state["packageEnabled"][target_id] = False
            elif target_id in self._custom_packages and self._custom_packages[target_id].get("requiresConfig"):
                self._state["packageEnabled"][target_id] = False
            elif self.node_binding(target_id)[1]:
                self._state["nodeEnabled"][self._node_state_key(target_id)] = False
        self._save_state()

    # ------------------------------------------------------------------
    # Package / Node Enable & Availability State Machine
    # ------------------------------------------------------------------

    @staticmethod
    def _node_state_key(node_type: str) -> str:
        return node_type.split("@", 1)[0] if node_type.startswith("custom.") else node_type

    def node_binding(self, node_type: str) -> tuple[str, bool, str, str | None]:
        if node_type in self._custom_node_bindings:
            return self._custom_node_bindings[node_type]
        if node_type.startswith("custom."):
            base = node_type.split("@", 1)[0]
            if base in self._custom_node_bindings:
                return self._custom_node_bindings[base]
            return (base, False, "node", None)
        return NODE_PACKAGE_BINDINGS.get(node_type, ("builtin.core", False, "node", None))

    def node_package_id(self, node_type: str) -> str:
        return self.node_binding(node_type)[0]

    def is_package_enabled(self, package_id: str) -> bool:
        if package_id == "builtin.core":
            return True
        if package_id in self._custom_packages:
            if package_id in self._state["packageEnabled"]:
                return bool(self._state["packageEnabled"][package_id])
            return bool(self._custom_packages[package_id].get("defaultEnabled", True))
        if package_id.startswith("custom."):
            return bool(self._state["packageEnabled"].get(package_id, True))
        pkg = BUILTIN_PACKAGE_MAP.get(package_id)
        if pkg is None:
            return True
        if pkg.get("requiredRuntimeKind") == "cloakbrowser" and not self.get_runtime_status().get("cloakbrowserInstalled"):
            return False
        if pkg["id"] in self._state["packageEnabled"]:
            return bool(self._state["packageEnabled"][pkg["id"]])
        return bool(pkg.get("defaultEnabled", True))

    def is_node_enabled(self, node_type: str) -> bool:
        pkg_id, requires_cfg, scope, _ = self.node_binding(node_type)
        if not self.is_package_enabled(pkg_id):
            return False
        if scope == "package":
            return True
        state_key = self._node_state_key(node_type)
        if state_key in self._state["nodeEnabled"]:
            return bool(self._state["nodeEnabled"][state_key])
        if node_type in self._state["nodeEnabled"]:
            return bool(self._state["nodeEnabled"][node_type])
        return not requires_cfg

    def _package_node_types(self, package_id: str) -> list[str]:
        if package_id in self._custom_packages:
            return [
                nt
                for nt, b in self._custom_node_bindings.items()
                if "@" in nt and b[0] == package_id
            ]
        specs = load_node_specs()
        return [
            n["type"]
            for n in specs.get("nodes", [])
            if self.node_package_id(n["type"]) == package_id
        ]

    def node_availability(self, node_type: str, *, custom_spec: dict[str, Any] | None = None) -> dict[str, Any]:
        if custom_spec is not None and custom_spec.get("packageId"):
            if custom_spec.get("available") is False:
                return {
                    "status": "missing_dependency",
                    "usable": False,
                    "enabled": False,
                    "configured": False,
                    "missingFields": ["dependency"],
                    "reason": f"自定义节点「{custom_spec.get('label', node_type)}」缺少依赖版本，请重新安装相关节点包。",
                    "configTarget": None,
                }
            pkg_id, requires_cfg, scope, target_id = self.node_binding(node_type)
            manager_pkg_id = str(custom_spec.get("managerPackageId") or pkg_id)
            if not requires_cfg:
                pkg_enabled = (
                    self.is_package_enabled(manager_pkg_id)
                    and self.is_package_enabled(str(custom_spec["packageId"]))
                    and self.is_node_enabled(node_type)
                )
                if not pkg_enabled:
                    return {
                        "status": "disabled",
                        "usable": False,
                        "enabled": False,
                        "configured": True,
                        "missingFields": [],
                        "reason": f"自定义节点「{custom_spec.get('label', node_type)}」已在节点管理器中停用。",
                        "configTarget": {"packageId": manager_pkg_id, "nodeType": node_type, "targetId": target_id},
                    }
                return {
                    "status": "available",
                    "usable": True,
                    "enabled": True,
                    "configured": True,
                    "missingFields": [],
                    "reason": "",
                    "configTarget": {"packageId": manager_pkg_id, "nodeType": node_type, "targetId": target_id} if target_id else None,
                }

        pkg_id, requires_cfg, scope, target_id = self.node_binding(node_type)
        pkg_meta = BUILTIN_PACKAGE_MAP.get(pkg_id)
        if pkg_meta and pkg_meta.get("requiredRuntimeKind") == "cloakbrowser":
            rt_status = self.get_runtime_status()
            if not rt_status.get("cloakbrowserInstalled"):
                return {
                    "status": "engine_missing",
                    "usable": False,
                    "enabled": False,
                    "configured": True,
                    "missingFields": ["cloakbrowser_binary"],
                    "reason": "未检测到开源 CloakBrowser 引擎，请前往「运行环境 -> CloakBrowser」安装后再启用。",
                    "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
                }
        pkg_enabled = self.is_package_enabled(pkg_id)
        node_enabled = self.is_node_enabled(node_type)

        if not requires_cfg:
            if not pkg_enabled or not node_enabled:
                return {
                    "status": "disabled",
                    "usable": False,
                    "enabled": False,
                    "configured": True,
                    "missingFields": [],
                    "reason": "节点已在节点管理器中停用。",
                    "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
                }
            return {
                "status": "available",
                "usable": True,
                "enabled": True,
                "configured": True,
                "missingFields": [],
                "reason": "",
                "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id} if target_id else None,
            }

        assert target_id is not None
        schema_obj = self.get_config_schema(target_id) or {"fields": []}
        masked_profiles = self.list_masked_profiles(target_id)
        valid_profiles = [p for p in masked_profiles if p["valid"]]

        if not valid_profiles:
            missing = (
                masked_profiles[0]["missingFields"]
                if masked_profiles
                else [
                    f["key"]
                    for f in schema_obj.get("fields", [])
                    if f.get("required") and _field_visible(f, {x["key"]: x.get("default") for x in schema_obj.get("fields", [])})
                ]
            )
            reason = f"该节点需要配置（缺失：{', '.join(missing) or '有效连接配置'}）并启用后才可使用。"
            if target_id == "ai.llm" and "agentLlmApiKey" in missing:
                reason = "当前选择复用桌面大模型，但全局模型 API Key 尚未配置；请先配置模型设置或新建独立模型配置。"
            return {
                "status": "needs_config",
                "usable": False,
                "enabled": False,
                "configured": False,
                "missingFields": missing,
                "reason": reason,
                "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
            }

        default_prof = next((p for p in valid_profiles if p["isDefault"]), valid_profiles[0])
        if default_prof.get("lastTestStatus") == "error":
            return {
                "status": "config_invalid",
                "usable": False,
                "enabled": bool(pkg_enabled and node_enabled),
                "configured": True,
                "missingFields": [],
                "reason": f"默认配置「{default_prof['name']}」上次连通性测试失败：{default_prof.get('lastTestError') or '请检查参数后重测'}。",
                "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
            }

        if not pkg_enabled or not node_enabled:
            return {
                "status": "disabled",
                "usable": False,
                "enabled": False,
                "configured": True,
                "missingFields": [],
                "reason": "节点已完成配置但当前处于停用状态，请在节点管理器中开启开关。",
                "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
            }

        return {
            "status": "available",
            "usable": True,
            "enabled": True,
            "configured": True,
            "missingFields": [],
            "reason": "",
            "configTarget": {"packageId": pkg_id, "nodeType": node_type, "targetId": target_id},
        }

    def set_package_enabled(self, package_id: str, enabled: bool) -> None:
        if package_id == "builtin.core":
            if not enabled:
                raise ValueError("基础节点包是核心运行底座，不支持关闭。")
            return
        pkg = BUILTIN_PACKAGE_MAP.get(package_id) or self._custom_packages.get(package_id)
        if pkg is None:
            if package_id.startswith("custom."):
                self._state["packageEnabled"][package_id] = bool(enabled)
                self._save_state()
                return
            raise ValueError(f"未知节点包：{package_id}")
        if enabled:
            if pkg.get("requiredRuntimeKind") == "cloakbrowser":
                if not self.get_runtime_status().get("cloakbrowserInstalled"):
                    raise ValueError("尚未安装开源 CloakBrowser 引擎，请前往「运行环境 -> CloakBrowser」安装后再启用此扩展包。")
            if pkg.get("requiresConfig") and pkg.get("configTargetId"):
                target_id = str(pkg["configTargetId"])
                if not any(p["valid"] for p in self.list_masked_profiles(target_id)):
                    raise ValueError(f"「{pkg['name']}」尚未完成必填配置，请先配置参数并测试保存后再启用。")
            else:
                node_types = self._package_node_types(package_id)
                has_free_node = any(not self.node_binding(nt)[1] for nt in node_types)
                has_valid_node = any(
                    self.node_binding(nt)[1]
                    and self.node_binding(nt)[3] is not None
                    and any(p["valid"] for p in self.list_masked_profiles(str(self.node_binding(nt)[3])))
                    for nt in node_types
                )
                if node_types and not has_free_node and not has_valid_node:
                    raise ValueError(f"「{pkg['name']}」内所有节点均需要配置，请先至少配置其中一个节点后再开启。")
        self._state["packageEnabled"][package_id] = bool(enabled)
        self._save_state()

    def set_node_enabled(self, node_type: str, enabled: bool) -> None:
        pkg_id, requires_cfg, scope, target_id = self.node_binding(node_type)
        if pkg_id == "builtin.core":
            if not enabled:
                raise ValueError("基础节点包内的节点不支持单独关闭。")
            return
        if scope == "package":
            self.set_package_enabled(pkg_id, enabled)
            return
        state_key = self._node_state_key(node_type)
        if enabled:
            if requires_cfg and target_id:
                if not any(p["valid"] for p in self.list_masked_profiles(target_id)):
                    raise ValueError("该节点尚未完成必填配置，请先点击「配置」填写参数并保存。")
            self._state["nodeEnabled"][state_key] = True
            self._state["packageEnabled"][pkg_id] = True
        else:
            self._state["nodeEnabled"][state_key] = False
        self._save_state()

    # ------------------------------------------------------------------
    # Connectivity Testing
    # ------------------------------------------------------------------

    async def test_profile(
        self,
        target_id: str,
        raw_values: dict[str, Any],
        *,
        profile_id: str | None = None,
        clear_secrets: list[str] | None = None,
        persist_status: bool = True,
    ) -> dict[str, Any]:
        schema = self.get_config_schema(target_id)
        if schema is None:
            raise ValueError(f"未知配置目标：{target_id}")
        existing = next((p for p in self._raw_profiles(target_id) if profile_id and p["id"] == profile_id), None)
        plain_values, encrypted, merged = self._merge_profile_draft(
            target_id,
            raw_values,
            existing,
            clear_secrets=clear_secrets,
        )
        is_unsaved_draft = existing is not None and (
            bool(clear_secrets)
            or plain_values != (existing.get("values") or {})
            or encrypted != (existing.get("encryptedSecrets") or {})
        )

        missing = self.validate_profile_values(target_id, merged)
        if missing:
            res = {"ok": False, "status": "error", "error": f"缺少必填项：{', '.join(missing)}", "latencyMs": 0.0}
            if existing and persist_status and not is_unsaved_draft:
                self._record_test_outcome(target_id, existing["id"], res)
            return res

        t0 = time.perf_counter()
        detail = ""
        try:
            detail = await self._run_connectivity_probe(target_id, merged)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            res = {"ok": True, "status": "ok", "detail": detail, "error": None, "latencyMs": latency_ms}
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            res = {"ok": False, "status": "error", "detail": "", "error": str(exc), "latencyMs": latency_ms}

        if existing and persist_status and not is_unsaved_draft:
            self._record_test_outcome(target_id, existing["id"], res)
        return res

    def _record_test_outcome(self, target_id: str, profile_id: str, res: dict[str, Any]) -> None:
        profiles = self._raw_profiles(target_id)
        for p in profiles:
            if p["id"] == profile_id:
                p["lastTestStatus"] = res.get("status")
                p["lastTestedAt"] = utc_now_iso()
                p["lastTestError"] = res.get("error")
        self._save_state()

    async def _run_connectivity_probe(self, target_id: str, values: dict[str, Any]) -> str:
        if target_id == "builtin.cache":
            driver = str(values.get("driver") or "sqlite_local")
            if driver == "sqlite_local":
                from geefox_actuator.engine.nodes.cache_nodes import ensure_sqlite_cache_schema  # noqa: PLC0415

                db_name = str(values.get("dbName") or "cache.db").strip()
                db_dir = (self.root.parent / "cache").resolve()
                db_dir.mkdir(parents=True, exist_ok=True)
                db_path = (db_dir / Path(db_name).name).resolve()
                with sqlite3.connect(db_path, timeout=5.0) as conn:
                    conn.execute("PRAGMA journal_mode=WAL")
                    ensure_sqlite_cache_schema(conn)
                    conn.execute("SELECT COUNT(*) FROM cache_entries").fetchone()
                return f"本地 SQLite 缓存就绪：{db_path.name}"
            if driver == "redis":
                import redis.asyncio as aioredis  # noqa: PLC0415

                url = str(values.get("connectionUrl") or "").strip()
                if url:
                    client = aioredis.from_url(url, socket_connect_timeout=4.0, socket_timeout=4.0, decode_responses=True)
                else:
                    client = aioredis.Redis(
                        host=str(values.get("host") or "127.0.0.1").strip(),
                        port=int(values.get("port") or 6379),
                        db=int(values.get("db") or 0),
                        username=str(values.get("username") or "").strip() or None,
                        password=str(values.get("password") or "") or None,
                        ssl=bool(values.get("tls", False)),
                        socket_connect_timeout=4.0,
                        socket_timeout=4.0,
                        decode_responses=True,
                    )
                try:
                    pong = await client.ping()
                    info = await client.info("server")
                    ver = info.get("redis_version", "unknown") if isinstance(info, dict) else "unknown"
                    return f"Redis PING={pong} · Server v{ver}"
                finally:
                    await client.aclose()
            if driver == "memcached":
                host = str(values.get("host") or "127.0.0.1").strip()
                port = int(values.get("port") or 11211)
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=4.0)
                try:
                    writer.write(b"version\r\n")
                    await writer.drain()
                    line = (await asyncio.wait_for(reader.readline(), timeout=3.0)).decode("utf-8", errors="ignore").strip()
                    return f"Memcached 响应：{line}"
                finally:
                    writer.close()
                    await writer.wait_closed()
            raise ValueError(f"不支持的缓存驱动：{driver}")

        if target_id == "ai.llm":
            if str(values.get("mode") or "reuse_agent") == "reuse_agent":
                cfg = self.read_agent_llm_settings()
                base_url = cfg["baseUrl"].rstrip("/")
                api_key = cfg["apiKey"].strip()
                model = cfg["model"]
            else:
                base_url = str(values.get("baseUrl") or "").rstrip("/")
                api_key = str(values.get("apiKey") or "").strip()
                model = str(values.get("model") or "gpt-4o-mini")
            async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
                resp = await client.get(f"{base_url}/models", headers={"Authorization": f"Bearer {api_key}"})
                if resp.status_code in (401, 403):
                    raise ValueError(f"模型服务鉴权失败（HTTP {resp.status_code}）。")
                if resp.status_code >= 500:
                    raise ValueError(f"模型服务异常（HTTP {resp.status_code}）。")
            return f"模型服务连通正常（目标模型：{model}）"

        if target_id == "doc.ocr":
            endpoint = str(values.get("endpointUrl") or "").strip()
            parsed = urlsplit(endpoint)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("请填写合法的 http:// 或 https:// OCR 接口地址。")
            headers: dict[str, str] = {}
            auth_type = str(values.get("authType") or "none")
            api_key = str(values.get("apiKey") or "").strip()
            if auth_type == "bearer" and api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            elif auth_type == "header" and api_key:
                headers[str(values.get("authHeaderName") or "Authorization")] = api_key
            async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
                resp = await client.request("OPTIONS", endpoint, headers=headers)
                if resp.status_code == 404:
                    raise ValueError(f"OCR 端点返回 404 Not Found：{endpoint}")
            return f"OCR 接口网络可达（HTTP {resp.status_code}）"

        if target_id == "net.http_request":
            base_url = str(values.get("baseUrl") or "").strip()
            if not base_url:
                return "配置校验通过（未指定固定 Base URL）。"
            parsed = urlsplit(base_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("Base URL 必须以 http:// 或 https:// 开头。")
            async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
                resp = await client.head(base_url)
            return f"Base URL 可达（HTTP {resp.status_code}）"

        if target_id == "net.notify":
            provider = str(values.get("provider") or "feishu")
            if provider == "smtp":
                import smtplib  # noqa: PLC0415

                host = str(values.get("smtpHost") or "").strip()
                port = int(values.get("smtpPort") or 465)
                user = str(values.get("smtpUser") or "").strip()
                pwd = str(values.get("smtpPassword") or "")
                use_tls = bool(values.get("smtpUseTls", True))

                def _probe_smtp() -> str:
                    if use_tls and port == 465:
                        with smtplib.SMTP_SSL(host, port, timeout=6) as srv:
                            srv.login(user, pwd)
                    else:
                        with smtplib.SMTP(host, port, timeout=6) as srv:
                            if use_tls:
                                srv.starttls()
                            srv.login(user, pwd)
                    return f"SMTP 登录验证通过（{host}:{port}）"

                return await asyncio.to_thread(_probe_smtp)
            url = str(values.get("webhookUrl") or "").strip()
            parsed = urlsplit(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("Webhook URL 必须以 http:// 或 https:// 开头。")
            async with httpx.AsyncClient(timeout=6.0, trust_env=False) as client:
                resp = await client.head(url)
            return f"Webhook 主机可达（HTTP {resp.status_code}，未发送打扰消息）"

        if target_id == "io.file":
            root_dir = Path(str(values.get("rootDir") or "").strip()).expanduser().resolve()
            root_dir.mkdir(parents=True, exist_ok=True)
            if not root_dir.is_dir():
                raise ValueError(f"路径不是有效目录：{root_dir}")
            if values.get("allowWrite"):
                probe = root_dir / f".geefox_write_test_{uuid.uuid4().hex[:6]}"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
                return f"目录读写权限正常：{root_dir}"
            list(root_dir.iterdir())[:1]
            return f"目录只读权限正常：{root_dir}"

        if target_id == "io.database":
            driver = str(values.get("driver") or "sqlite")
            if driver == "sqlite":
                raw_path = Path(str(values.get("sqlitePath") or "geefox_data.db").strip())
                db_path = raw_path if raw_path.is_absolute() else (self.root.parent / "db" / raw_path)
                db_path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(db_path, timeout=5.0) as conn:
                    conn.execute("SELECT 1").fetchone()
                return f"SQLite 连接正常：{db_path}"
            if driver == "postgresql":
                import pg8000.dbapi as pg8000  # noqa: PLC0415

                def _probe_pg() -> str:
                    conn = pg8000.connect(
                        host=str(values.get("host") or "127.0.0.1"),
                        port=int(values.get("port") or 5432),
                        database=str(values.get("database") or ""),
                        user=str(values.get("username") or ""),
                        password=str(values.get("password") or ""),
                        timeout=5,
                    )
                    try:
                        cur = conn.cursor()
                        cur.execute("SELECT 1")
                        cur.fetchone()
                    finally:
                        conn.close()
                    return "PostgreSQL 连接正常（SELECT 1 通过）"

                return await asyncio.to_thread(_probe_pg)
            if driver == "mysql":
                import pymysql  # noqa: PLC0415

                def _probe_mysql() -> str:
                    conn = pymysql.connect(
                        host=str(values.get("host") or "127.0.0.1"),
                        port=int(values.get("port") or 3306),
                        database=str(values.get("database") or ""),
                        user=str(values.get("username") or ""),
                        password=str(values.get("password") or ""),
                        connect_timeout=5,
                        read_timeout=5,
                    )
                    try:
                        with conn.cursor() as cur:
                            cur.execute("SELECT 1")
                            cur.fetchone()
                    finally:
                        conn.close()
                    return "MySQL 连接正常（SELECT 1 通过）"

                return await asyncio.to_thread(_probe_mysql)
            raise ValueError(f"不支持的数据库类型：{driver}")

        if target_id == "system.shell":
            cmds = [c.strip() for c in str(values.get("allowedCommands") or "").split(",") if c.strip()]
            found = [c for c in cmds if shutil.which(c) is not None]
            missing_cmds = [c for c in cmds if shutil.which(c) is None]
            if not found and missing_cmds:
                raise ValueError(f"未在系统 PATH 中找到命令：{', '.join(missing_cmds)}")
            note = f"；未找到：{', '.join(missing_cmds)}" if missing_cmds else ""
            return f"白名单命令可用：{', '.join(found)}{note}"

        if target_id == "builtin.cloakbrowser":
            try:
                cap = int(values.get("maxConcurrentInstances", 4))
            except (TypeError, ValueError) as exc:
                raise ValueError("单任务并发实例上限必须为整数（1 到 16）。") from exc
            if cap < 1 or cap > 16:
                raise ValueError("单任务并发实例上限必须在 1 到 16 之间。")
            rt_status = self.get_runtime_status()
            if not rt_status.get("cloakbrowserInstalled"):
                raise ValueError("未检测到开源 CloakBrowser 引擎，请前往「运行环境 -> CloakBrowser」下载或指定可执行文件。")
            raw_dir = str(values.get("profileVaultDir") or "").strip()
            vault_dir = (
                (Path(raw_dir).expanduser() if Path(raw_dir).expanduser().is_absolute() else (self.vault_base_dir / raw_dir))
                if raw_dir
                else (self.vault_base_dir / "cloak-profiles")
            ).resolve()
            vault_dir.mkdir(parents=True, exist_ok=True)
            probe_file = vault_dir / f".geefox_vault_probe_{uuid.uuid4().hex[:6]}"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink(missing_ok=True)
            return f"CloakBrowser 引擎就绪 · 并发上限 {cap} · 档案库可写：{vault_dir}"

        if target_id in self._custom_probes:
            from geefox_actuator.engine.custom_nodes import probe_custom_config  # noqa: PLC0415

            bundle, node_def = self._custom_probes[target_id]
            return await probe_custom_config(bundle, node_def, values)

        return "配置格式合法"

    # ------------------------------------------------------------------
    # Dynamic Catalog & Manager Payload Enrichment
    # ------------------------------------------------------------------

    @staticmethod
    def _aggregate_package_status(
        *,
        enabled: bool,
        requires_config: bool,
        pkg_nodes: list[dict[str, Any]],
        missing_dep: bool = False,
    ) -> str:
        if missing_dep:
            return "missing_dependency"
        statuses = {n["availability"]["status"] for n in pkg_nodes}
        if "missing_dependency" in statuses:
            return "missing_dependency"
        if not enabled:
            if requires_config and statuses == {"needs_config"}:
                return "needs_config"
            if statuses == {"needs_config"} and not any(n.get("requiresConfig") is False for n in pkg_nodes):
                return "needs_config"
            return "disabled"
        if statuses == {"available"} or not pkg_nodes:
            return "available"
        if "config_invalid" in statuses:
            return "config_invalid"
        if "available" in statuses and (statuses & {"needs_config", "disabled"}):
            return "partial"
        if "needs_config" in statuses:
            return "needs_config"
        return "disabled"

    def enrich_catalog(
        self,
        raw_catalog: dict[str, Any],
        custom_packages: dict[str, Any] | None = None,
        custom_bundles: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return a fresh catalog dict with package metadata, profiles, and live availability."""
        if custom_bundles is not None:
            self.sync_custom_packages(custom_bundles, custom_packages)

        catalog = {
            "version": raw_catalog.get("version", "1.0"),
            "categories": deepcopy(raw_catalog.get("categories", [])),
            "packages": [],
            "nodes": [],
        }

        enriched_nodes: list[dict[str, Any]] = []
        nodes_by_pkg: dict[str, list[dict[str, Any]]] = {pkg["id"]: [] for pkg in BUILTIN_PACKAGES}

        for raw_node in raw_catalog.get("nodes", []):
            node = deepcopy(raw_node)
            custom_pkg_id = node.get("packageId")
            if custom_pkg_id:
                pkg_id, requires_cfg, scope, target_id = self.node_binding(node["type"])
                mgr_pkg_id = str(raw_node.get("managerPackageId") or pkg_id)
                availability = self.node_availability(node["type"], custom_spec=raw_node)
                profiles = self.list_masked_profiles(target_id) if target_id else []
                node["managerPackageId"] = mgr_pkg_id
                node["requiresConfig"] = requires_cfg
                node["configScope"] = scope
                node["configTargetId"] = target_id
                node["profiles"] = [
                    {
                        "id": p["id"],
                        "name": p["name"],
                        "isDefault": p["isDefault"],
                        "valid": p["valid"],
                        "lastTestStatus": p.get("lastTestStatus"),
                    }
                    for p in profiles
                ]
                node["availability"] = availability
                enriched_nodes.append(node)
                nodes_by_pkg.setdefault(mgr_pkg_id, []).append(node)
                continue

            pkg_id, requires_cfg, scope, target_id = self.node_binding(node["type"])
            availability = self.node_availability(node["type"])
            profiles = self.list_masked_profiles(target_id) if target_id else []
            node["managerPackageId"] = pkg_id
            node["requiresConfig"] = requires_cfg
            node["configScope"] = scope
            node["configTargetId"] = target_id
            node["profiles"] = [
                {
                    "id": p["id"],
                    "name": p["name"],
                    "isDefault": p["isDefault"],
                    "valid": p["valid"],
                    "lastTestStatus": p.get("lastTestStatus"),
                }
                for p in profiles
            ]
            node["availability"] = availability
            enriched_nodes.append(node)
            nodes_by_pkg.setdefault(pkg_id, []).append(node)

        packages_out: list[dict[str, Any]] = []
        for base_pkg in BUILTIN_PACKAGES:
            pkg = deepcopy(base_pkg)
            pkg_nodes = nodes_by_pkg.get(pkg["id"], [])
            pkg["enabled"] = self.is_package_enabled(pkg["id"])
            pkg["nodeCount"] = len(pkg_nodes)
            pkg["nodeTypes"] = [n["type"] for n in pkg_nodes]

            target_id = pkg.get("configTargetId")
            pkg["configSchema"] = deepcopy(CONFIG_SCHEMAS[target_id]) if target_id and target_id in CONFIG_SCHEMAS else None
            pkg["profiles"] = self.list_masked_profiles(target_id) if target_id else []

            pkg["nodeConfigs"] = {
                n["type"]: {
                    "nodeType": n["type"],
                    "label": n["label"],
                    "requiresConfig": n["requiresConfig"],
                    "configScope": n["configScope"],
                    "configTargetId": n["configTargetId"],
                    "availability": n["availability"],
                    "configSchema": deepcopy(CONFIG_SCHEMAS[n["configTargetId"]]) if n.get("configTargetId") in CONFIG_SCHEMAS else None,
                    "profiles": self.list_masked_profiles(n["configTargetId"]) if n.get("configTargetId") else [],
                }
                for n in pkg_nodes
            }

            statuses = {n["availability"]["status"] for n in pkg_nodes}
            req_kind = pkg.get("requiredRuntimeKind")
            if req_kind:
                rt_status = self.get_runtime_status()
                pkg["requiredRuntimeKind"] = req_kind
                pkg["engineStatus"] = {
                    "installed": bool(rt_status.get("cloakbrowserInstalled")),
                    "active": bool(rt_status.get("cloakbrowserActive")),
                    "runtimeId": rt_status.get("activeRuntimeId"),
                    "runtimeName": rt_status.get("activeRuntimeName"),
                }
            if "engine_missing" in statuses:
                pkg["enabled"] = False
                pkg_status = "engine_missing"
            elif not pkg["enabled"]:
                pkg_status = "needs_config" if pkg.get("requiresConfig") and statuses == {"needs_config"} else "disabled"
                if statuses & {"needs_config"} and not pkg.get("requiresConfig") and not any(
                    self.node_binding(n["type"])[1] and any(p["valid"] for p in self.list_masked_profiles(str(self.node_binding(n["type"])[3])))
                    for n in pkg_nodes
                ) and not any(not self.node_binding(n["type"])[1] for n in pkg_nodes):
                    pkg_status = "needs_config"
            elif statuses == {"available"}:
                pkg_status = "available"
            elif "config_invalid" in statuses:
                pkg_status = "config_invalid"
            elif "available" in statuses and (statuses & {"needs_config", "disabled"}):
                pkg_status = "partial"
            elif "needs_config" in statuses:
                pkg_status = "needs_config"
            else:
                pkg_status = "disabled"
            pkg["status"] = pkg_status
            pkg["editable"] = False
            pkg["exportable"] = False
            packages_out.append(pkg)

        seen_v2_bundle_ids: set[str] = set()
        if custom_bundles:
            grouped_v2: dict[str, list[Any]] = {}
            for cb in custom_bundles.values():
                grouped_v2.setdefault(cb.manifest.id, []).append(cb)
            for bundle_id, versions in sorted(grouped_v2.items()):
                seen_v2_bundle_ids.add(bundle_id)
                versions_sorted = sorted(
                    versions,
                    key=lambda item: tuple(int(x) for x in item.manifest.version.split(".")),
                    reverse=True,
                )
                latest = versions_sorted[0]
                pkg_nodes = nodes_by_pkg.get(bundle_id, [])
                pkg_meta = self._custom_packages.get(bundle_id, {})
                pkg_target_id = pkg_meta.get("configTargetId")
                pkg_requires_cfg = bool(pkg_meta.get("requiresConfig"))
                pkg_enabled = self.is_package_enabled(bundle_id)
                pkg_status = self._aggregate_package_status(
                    enabled=pkg_enabled,
                    requires_config=pkg_requires_cfg,
                    pkg_nodes=pkg_nodes,
                )
                packages_out.append({
                    "id": bundle_id,
                    "name": latest.manifest.name,
                    "description": latest.manifest.description or "本地创建的自定义节点包 (.gfn v2)",
                    "version": latest.manifest.version,
                    "source": "local_custom",
                    "author": latest.manifest.author or "本地自定义",
                    "icon": latest.manifest.icon or "Package",
                    "themeColor": latest.manifest.themeColor or "#14b8a6",
                    "removable": True,
                    "lockEnabled": False,
                    "editable": True,
                    "exportable": True,
                    "requiresConfig": pkg_requires_cfg,
                    "configScope": pkg_meta.get("configScope", "none"),
                    "configTargetId": pkg_target_id,
                    "enabled": pkg_enabled,
                    "nodeCount": len(pkg_nodes),
                    "nodeTypes": [n["type"] for n in pkg_nodes],
                    "status": pkg_status,
                    "configSchema": deepcopy(self.get_config_schema(pkg_target_id)) if pkg_target_id else None,
                    "profiles": self.list_masked_profiles(pkg_target_id) if pkg_target_id else [],
                    "nodeConfigs": {
                        n["type"]: {
                            "nodeType": n["type"],
                            "label": n["label"],
                            "requiresConfig": bool(n.get("requiresConfig")),
                            "configScope": n.get("configScope", "node"),
                            "configTargetId": n.get("configTargetId"),
                            "availability": n["availability"],
                            "configSchema": deepcopy(self.get_config_schema(n.get("configTargetId"))) if n.get("configTargetId") else None,
                            "profiles": self.list_masked_profiles(n["configTargetId"]) if n.get("configTargetId") else [],
                        }
                        for n in pkg_nodes
                    },
                    "formatVersion": 2,
                    "permissions": list(latest.manifest.permissions),
                    "registryMeta": latest.manifest.registryMeta,
                })

        # Group legacy v1 local .gfn packages by packageId
        if custom_packages:
            grouped_v1: dict[str, list[Any]] = {}
            for cp in custom_packages.values():
                if hasattr(cp, "bundle"):
                    continue
                if cp.manifest.id in seen_v2_bundle_ids:
                    continue
                grouped_v1.setdefault(cp.manifest.id, []).append(cp)
            for custom_pkg_id, versions in sorted(grouped_v1.items()):
                versions_sorted = sorted(
                    versions,
                    key=lambda item: tuple(int(x) for x in item.manifest.version.split(".")),
                    reverse=True,
                )
                latest = versions_sorted[0]
                pkg_nodes = nodes_by_pkg.get(custom_pkg_id, [])
                pkg_enabled = self.is_package_enabled(custom_pkg_id) and all(
                    n["availability"]["usable"] for n in pkg_nodes
                )
                pkg_status = (
                    "disabled" if not self.is_package_enabled(custom_pkg_id)
                    else "available" if pkg_nodes and all(n["availability"]["usable"] for n in pkg_nodes)
                    else "missing_dependency"
                )
                packages_out.append({
                    "id": custom_pkg_id,
                    "name": latest.node.label,
                    "description": latest.node.description or "本地安装的自定义封装节点包 (.gfn)",
                    "version": latest.manifest.version,
                    "source": "local_custom",
                    "author": "本地自定义",
                    "icon": "Package",
                    "themeColor": "#14b8a6",
                    "removable": True,
                    "lockEnabled": False,
                    "editable": False,
                    "exportable": True,
                    "requiresConfig": False,
                    "configScope": "node",
                    "configTargetId": None,
                    "enabled": pkg_enabled or self.is_package_enabled(custom_pkg_id),
                    "nodeCount": len(pkg_nodes),
                    "nodeTypes": [n["type"] for n in pkg_nodes],
                    "status": pkg_status,
                    "configSchema": None,
                    "profiles": [],
                    "nodeConfigs": {
                        n["type"]: {
                            "nodeType": n["type"],
                            "label": n["label"],
                            "requiresConfig": False,
                            "configScope": "node",
                            "configTargetId": None,
                            "availability": n["availability"],
                            "configSchema": None,
                            "profiles": [],
                        }
                        for n in pkg_nodes
                    },
                    "formatVersion": latest.manifest.formatVersion,
                    "permissions": [],
                    "registryMeta": None,
                })

        catalog["packages"] = packages_out
        catalog["nodes"] = enriched_nodes
        return catalog
