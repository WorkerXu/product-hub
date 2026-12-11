"""Shared public summary sanitizers (strict allowlists & URL/DSN scrubbing).

Used by both backend public summaries and MCP discovery tools (`list_capabilities`,
`list_output_targets`, `list_runtimes`) to guarantee zero plaintext credential leakage.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from backend.code_flow_security import is_masked_placeholder, mask_secret_value


def _format_safe_host(parsed: Any) -> str:
    hostname = parsed.hostname
    if not hostname:
        return ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parsed.port
    except ValueError:
        return ""
    return f"{host}:{port}" if port is not None else host


def sanitize_url_origin(raw_url: Any) -> str:
    """Return ONLY `scheme://host[:port]`, stripping userinfo, path tokens, query, and fragment."""
    text = str(raw_url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        return ""
    host = _format_safe_host(parsed)
    if not host:
        return ""
    return f"{scheme}://{host}"


def sanitize_url_safe(raw_url: Any, *, include_path: bool = False) -> str:
    """Strip userinfo (`user:pass@`), query strings, and fragments from a URL/DSN."""
    origin = sanitize_url_origin(raw_url)
    if not origin:
        return ""
    if not include_path:
        return origin
    try:
        parsed = urlsplit(str(raw_url or "").strip())
    except ValueError:
        return origin
    path = parsed.path or ""
    return f"{origin}{path}"


def count_custom_headers(raw_headers: Any) -> int:
    """Return a safe count of custom headers without ever exposing header names or values."""
    if raw_headers is None:
        return 0
    if isinstance(raw_headers, dict):
        return sum(1 for k in raw_headers.keys() if str(k or "").strip())
    if isinstance(raw_headers, list):
        count = 0
        for item in raw_headers:
            if isinstance(item, dict):
                if str(item.get("key") or item.get("name") or "").strip():
                    count += 1
            elif isinstance(item, str) and item.strip():
                count += 1
        return count
    if isinstance(raw_headers, str):
        text = raw_headers.strip()
        if not text:
            return 0
        try:
            parsed = json.loads(text)
            if isinstance(parsed, (dict, list)):
                return count_custom_headers(parsed)
        except Exception:
            pass
        return sum(1 for line in text.splitlines() if line.strip())
    return 0


def _ensure_safe_masked_secrets(raw_masked: Any) -> dict[str, str]:
    if not isinstance(raw_masked, dict):
        return {}
    out: dict[str, str] = {}
    for raw_k, raw_v in raw_masked.items():
        k = str(raw_k)
        v = str(raw_v or "").strip()
        if not v:
            out[k] = ""
        elif is_masked_placeholder(v) or v.endswith("(需重填)"):
            out[k] = v
        else:
            out[k] = mask_secret_value(v)
    return out


# Strict per-capability allowlists of non-secret scalar fields.
_CAPABILITY_SCALAR_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "io.cache": (
        "driver",
        "dbName",
        "maxEntries",
        "host",
        "port",
        "db",
        "username",
        "tls",
        "keyPrefix",
        "defaultTtlSeconds",
    ),
    "ai.llm": (
        "mode",
        "model",
        "defaultTemperature",
    ),
    "doc.ocr": (
        "method",
        "authType",
        "authHeaderName",
        "payloadMode",
        "imageFieldName",
        "includeDataUriPrefix",
        "textJmespath",
        "linesJmespath",
    ),
    "io.database": (
        "driver",
        "sqlitePath",
        "host",
        "port",
        "database",
        "username",
    ),
    "io.file": (
        "rootDir",
        "allowWrite",
    ),
    "net.notify": (
        "provider",
        "smtpHost",
        "smtpPort",
        "smtpUser",
        "smtpFrom",
        "smtpTo",
        "smtpUseTls",
    ),
    "net.http_request": (
        "authType",
        "authHeaderName",
        "username",
    ),
    "builtin.cloakbrowser": (
        "maxConcurrentInstances",
        "defaultGeoipMode",
        "defaultWebrtcMode",
        "defaultViewportMode",
        "defaultHumanizePreset",
        "profileVaultDir",
        "autoCleanupEphemeral",
    ),
}


def sanitize_capability_profile(cap_key: str, prof: dict[str, Any]) -> dict[str, Any]:
    """Return a strictly allowlisted, credential-free summary for a Node Manager profile."""
    configured_secrets = [str(k) for k in (prof.get("configuredSecrets") or []) if str(k)]
    masked_secrets = _ensure_safe_masked_secrets(prof.get("maskedSecrets"))
    raw_values = prof.get("values") if isinstance(prof.get("values"), dict) else {}

    allowed_scalars = _CAPABILITY_SCALAR_ALLOWLIST.get(cap_key, ())
    safe_config: dict[str, Any] = {}
    for field_name in allowed_scalars:
        val = raw_values.get(field_name)
        if isinstance(val, (str, int, float, bool)) and val != "":
            safe_config[field_name] = val

    # Per-capability sanitized URL / header / JSON fields (NEVER pass raw values through).
    if cap_key == "io.cache":
        raw_conn = str(raw_values.get("connectionUrl") or "").strip()
        if raw_conn:
            safe_config["connectionUrlConfigured"] = True
            origin = sanitize_url_origin(raw_conn)
            if origin:
                safe_config["connectionOrigin"] = origin
    elif cap_key == "ai.llm":
        raw_base = str(raw_values.get("baseUrl") or "").strip()
        if raw_base:
            clean_base = sanitize_url_safe(raw_base, include_path=True)
            if clean_base:
                safe_config["baseUrl"] = clean_base
    elif cap_key == "doc.ocr":
        raw_endpoint = str(raw_values.get("endpointUrl") or "").strip()
        if raw_endpoint:
            clean_ep = sanitize_url_safe(raw_endpoint, include_path=True)
            if clean_ep:
                safe_config["endpointUrl"] = clean_ep
            safe_config["endpointConfigured"] = True
        hdr_cnt = count_custom_headers(raw_values.get("extraHeaders"))
        if hdr_cnt > 0:
            safe_config["headerCount"] = hdr_cnt
        raw_static = raw_values.get("staticBodyJson")
        if raw_static not in (None, "", "{}", {}):
            safe_config["hasStaticBody"] = True
    elif cap_key == "net.notify":
        raw_webhook = str(raw_values.get("webhookUrl") or "").strip()
        if raw_webhook:
            safe_config["webhookConfigured"] = True
            origin = sanitize_url_origin(raw_webhook)
            if origin:
                safe_config["webhookOrigin"] = origin
    elif cap_key == "net.http_request":
        raw_base = str(raw_values.get("baseUrl") or "").strip()
        if raw_base:
            clean_base = sanitize_url_safe(raw_base, include_path=True)
            if clean_base:
                safe_config["baseUrl"] = clean_base
        hdr_cnt = count_custom_headers(raw_values.get("defaultHeaders"))
        if hdr_cnt > 0:
            safe_config["headerCount"] = hdr_cnt

    return {
        "id": prof.get("id"),
        "name": prof.get("name"),
        "isDefault": bool(prof.get("isDefault")),
        "valid": bool(prof.get("valid", True)),
        "missingFields": list(prof.get("missingFields") or []),
        "configuredSecrets": configured_secrets,
        "maskedSecrets": masked_secrets,
        "lastTestStatus": prof.get("lastTestStatus"),
        "config": safe_config,
    }


def sanitize_output_target_summary(kind: str, config: dict[str, Any]) -> str:
    """Produce a credential-free public summary string for an output target."""
    cfg = config if isinstance(config, dict) else {}
    if kind == "kafka":
        topic = f" · {cfg.get('topic')}" if cfg.get("topic") else ""
        return f"{cfg.get('bootstrapServers', '')}{topic}"
    if kind == "rabbitmq":
        dest = cfg.get("queue") or (
            f"{cfg.get('exchange')}/{cfg.get('routingKey')}" if cfg.get("exchange") else cfg.get("routingKey")
        )
        suffix = f" · {dest}" if dest else ""
        if cfg.get("url"):
            origin = sanitize_url_origin(cfg.get("url")) or "AMQP URL"
            return f"{origin}{suffix}"
        return f"{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 5672)}{cfg.get('virtualHost', '/')}{suffix}"
    if kind == "redis_stream":
        stream = f" · {cfg.get('streamKey')}" if cfg.get("streamKey") else ""
        return f"{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 6379)}/{cfg.get('db', 0)}{stream}"
    if kind == "webhook":
        method = str(cfg.get("method") or "POST").upper()
        origin = sanitize_url_origin(cfg.get("url")) or "webhook"
        return f"{method} {origin}"
    return ""


def sanitize_output_target_public(target: dict[str, Any], *, compact: bool = False) -> dict[str, Any]:
    """Return a strictly allowlisted, credential-free representation of an output target."""
    kind = str(target.get("kind") or "")
    cfg = target.get("config") if isinstance(target.get("config"), dict) else {}

    safe_cfg: dict[str, Any] = {}
    if kind == "kafka":
        for key in ("bootstrapServers", "topic", "acks", "compressionType", "securityProtocol", "saslMechanism", "saslUsername"):
            val = cfg.get(key)
            if isinstance(val, (str, int, float, bool)) and val != "":
                safe_cfg[key] = val
        safe_cfg["hasSaslPassword"] = bool(cfg.get("hasSaslPassword") or cfg.get("saslPassword"))
    elif kind == "rabbitmq":
        for key in ("host", "port", "virtualHost", "username", "ssl", "exchange", "routingKey", "queue", "persistent"):
            val = cfg.get(key)
            if isinstance(val, (str, int, float, bool)) and val != "":
                safe_cfg[key] = val
        raw_url = str(cfg.get("url") or "").strip()
        if raw_url:
            safe_cfg["urlConfigured"] = True
            origin = sanitize_url_origin(raw_url)
            if origin:
                safe_cfg["urlOrigin"] = origin
        safe_cfg["hasPassword"] = bool(cfg.get("hasPassword") or cfg.get("password"))
    elif kind == "redis_stream":
        for key in ("host", "port", "db", "username", "ssl", "streamKey", "maxLen"):
            val = cfg.get(key)
            if isinstance(val, (str, int, float, bool)) and val != "":
                safe_cfg[key] = val
        safe_cfg["hasPassword"] = bool(cfg.get("hasPassword") or cfg.get("password"))
    elif kind == "webhook":
        for key in ("method", "authType", "authHeaderName", "timeoutSec"):
            val = cfg.get(key)
            if isinstance(val, (str, int, float, bool)) and val != "":
                safe_cfg[key] = val
        raw_url = str(cfg.get("url") or "").strip()
        if raw_url:
            safe_cfg["urlConfigured"] = True
            origin = sanitize_url_origin(raw_url)
            if origin:
                safe_cfg["urlOrigin"] = origin
        hdr_cnt = count_custom_headers(cfg.get("headers"))
        if hdr_cnt > 0:
            safe_cfg["headerCount"] = hdr_cnt
        safe_cfg["hasAuthToken"] = bool(cfg.get("hasAuthToken") or cfg.get("authToken"))

    summary = sanitize_output_target_summary(kind, cfg)
    out: dict[str, Any] = {
        "id": target.get("id"),
        "name": target.get("name"),
        "kind": kind,
        "isDefault": bool(target.get("isDefault")),
        "summary": summary,
    }
    if not compact:
        out["config"] = safe_cfg
        if target.get("createdAt") is not None:
            out["createdAt"] = target.get("createdAt")
        if target.get("updatedAt") is not None:
            out["updatedAt"] = target.get("updatedAt")
    return out


def sanitize_runtime_public(runtime: dict[str, Any], *, compact: bool = False) -> dict[str, Any]:
    """Return a strictly allowlisted, credential-free representation of a runtime profile."""
    install = runtime.get("installation") if isinstance(runtime.get("installation"), dict) else None
    probe = runtime.get("probe") if isinstance(runtime.get("probe"), dict) else None
    raw_proxy = str(runtime.get("proxyUrl") or "").strip()
    raw_cdp = str(runtime.get("cdpEndpoint") or "").strip()

    if compact:
        item: dict[str, Any] = {
            "id": runtime.get("id"),
            "name": runtime.get("name"),
            "kind": runtime.get("kind"),
            "isDefault": bool(runtime.get("isDefault")),
            "installed": bool(install.get("installed")) if install is not None else None,
            "connectionMode": runtime.get("connectionMode"),
            "proxyConfigured": bool(raw_proxy),
            "cdpConfigured": bool(raw_cdp),
        }
        return item

    out: dict[str, Any] = {
        "id": runtime.get("id"),
        "name": runtime.get("name"),
        "kind": runtime.get("kind"),
        "tag": runtime.get("tag"),
        "isDefault": bool(runtime.get("isDefault")),
        "summary": runtime.get("summary"),
        "features": list(runtime.get("features") or []),
        "connectionMode": runtime.get("connectionMode"),
        "headless": bool(runtime.get("headless")),
        "tabIsolation": runtime.get("tabIsolation"),
        "proxyConfigured": bool(raw_proxy),
        "cdpConfigured": bool(raw_cdp),
        "installation": {
            "installed": bool(install.get("installed")),
            "packageInstalled": bool(install.get("packageInstalled", False)),
            "configuredPathMissing": bool(install.get("configuredPathMissing", False)),
        } if install is not None else None,
        "probe": {
            "status": probe.get("status"),
            "mode": probe.get("mode"),
        } if probe is not None else None,
        "updatedAt": runtime.get("updatedAt"),
    }
    if raw_proxy:
        proxy_origin = sanitize_url_origin(raw_proxy)
        if proxy_origin:
            out["proxyOrigin"] = proxy_origin
    if raw_cdp:
        cdp_origin = sanitize_url_origin(raw_cdp)
        if cdp_origin:
            out["cdpOrigin"] = cdp_origin
    return out
