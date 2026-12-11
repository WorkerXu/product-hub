"""Executors for Network & Notification nodes (`net.http_request`, `net.notify`)."""

from __future__ import annotations

import asyncio
import base64
from email.message import EmailMessage
import hashlib
import hmac
import json
from pathlib import Path
import smtplib
import time
from typing import Any
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx
import jmespath

from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.nodes.data_nodes import _load_artifact_or_file
from geefox_actuator.engine.resolver import resolve_kv_pairs, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


def _parse_json_obj(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        parsed = json.loads(val)
        if not isinstance(parsed, dict):
            raise ValueError("JSON 负载必须是一个 JSON 对象。")
        return parsed
    return {}


async def exec_net_http_request(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    proxy_context: Any = None,
) -> dict[str, Any]:
    cfg = node.config
    method = str(resolve_value(cfg.get("method", "GET"), scope) or "GET").strip().upper()
    raw_url = str(resolve_value(cfg.get("url", ""), scope) or "").strip()
    if not raw_url:
        raise ValueError("HTTP 请求节点缺少目标 URL。")

    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    profile_vals: dict[str, Any] = {}
    if node_manager is not None:
        if profile_id:
            profile_vals = node_manager.resolve_profile("net.http_request", profile_id)["values"]
        elif node_manager.list_masked_profiles("net.http_request"):
            try:
                profile_vals = node_manager.resolve_profile("net.http_request", "")["values"]
            except ValueError:
                profile_vals = {}

    base_url = str(profile_vals.get("baseUrl") or "").strip()
    is_relative = raw_url.startswith(("/", "./", "../", "?"))
    if is_relative:
        if not base_url:
            raise ValueError(f"填写了相对路径「{raw_url}」，但未在配置中选择带 Base URL 的 HTTP 服务配置。")
        target_url = urljoin(base_url.rstrip("/") + "/", raw_url.lstrip("/"))
    else:
        target_url = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"

    parsed = urlsplit(target_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"无效的 HTTP URL：{target_url}")

    should_apply_profile = bool(profile_id) or is_relative or not base_url or target_url.startswith(base_url.rstrip("/"))
    headers: dict[str, str] = {}
    auth_tuple: tuple[str, str] | None = None
    if profile_vals and should_apply_profile:
        for pair in profile_vals.get("defaultHeaders") or []:
            if isinstance(pair, dict) and pair.get("key"):
                headers[str(pair["key"])] = str(pair.get("value", ""))
        auth_type = str(profile_vals.get("authType") or "none")
        api_key = str(profile_vals.get("apiKey") or "").strip()
        if auth_type == "bearer" and api_key:
            headers.setdefault("Authorization", f"Bearer {api_key}")
        elif auth_type == "header" and api_key:
            hname = str(profile_vals.get("authHeaderName") or "X-API-Key").strip()
            headers.setdefault(hname, api_key)
        elif auth_type == "basic" and profile_vals.get("username"):
            auth_tuple = (str(profile_vals.get("username") or ""), str(profile_vals.get("password") or ""))

    if bool(resolve_value(cfg.get("inheritBrowserSession", False), scope)) and session.is_started and session.context is not None:
        cookies = await session.context.cookies([target_url])
        if cookies and not any(k.lower() == "cookie" for k in headers):
            headers["Cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        if not any(k.lower() == "user-agent" for k in headers):
            try:
                ua = await session.current_page.evaluate("() => navigator.userAgent")
                if ua:
                    headers["User-Agent"] = str(ua)
            except Exception:
                pass

    node_headers = {k: str(v) for k, v in resolve_kv_pairs(cfg.get("headers", []), scope).items()}
    headers.update(node_headers)
    query_params = {k: str(v) for k, v in resolve_kv_pairs(cfg.get("queryParams", []), scope).items()}

    body_type = str(resolve_value(cfg.get("bodyType", "none"), scope) or "none")
    req_kwargs: dict[str, Any] = {"headers": headers}
    if query_params:
        merged_params = httpx.QueryParams(httpx.URL(url).params).merge(query_params)
        req_kwargs["params"] = merged_params
    if auth_tuple:
        req_kwargs["auth"] = auth_tuple
    if method not in ("GET", "HEAD", "OPTIONS"):
        if body_type == "json":
            raw_json = resolve_value(cfg.get("jsonBody", "{}"), scope)
            req_kwargs["json"] = json.loads(raw_json) if isinstance(raw_json, str) and raw_json.strip() else (raw_json or {})
        elif body_type == "form":
            req_kwargs["data"] = {k: str(v) for k, v in resolve_kv_pairs(cfg.get("formFields", []), scope).items()}
        elif body_type == "multipart":
            req_kwargs["data"] = {k: str(v) for k, v in resolve_kv_pairs(cfg.get("formFields", []), scope).items()}
            file_map = resolve_kv_pairs(cfg.get("multipartFiles", []), scope)
            files_arg: list[tuple[str, tuple[str, bytes, str]]] = []
            for field_name, ref in file_map.items():
                fname, fbytes, fmime = _load_artifact_or_file(str(ref), session.artifacts)
                files_arg.append((field_name, (fname, fbytes, fmime)))
            if files_arg:
                req_kwargs["files"] = files_arg
        elif body_type == "raw":
            req_kwargs["content"] = str(resolve_value(cfg.get("rawBody", ""), scope) or "").encode("utf-8")

    proxy_url = str(resolve_value(cfg.get("proxyUrl", ""), scope) or "").strip()
    raw_proxy_mode = resolve_value(cfg.get("proxyMode", "inherit"), scope)
    proxy_mode = str(raw_proxy_mode or "inherit").strip().lower()
    if "proxyMode" not in cfg and proxy_url:
        proxy_mode = "custom"
    proxy_profile_id = str(resolve_value(cfg.get("proxyProfileId", ""), scope) or "").strip() or None

    from ...browser.proxy import httpx_proxy_url, resolve_proxy_spec_from_context

    proxy_spec = resolve_proxy_spec_from_context(
        mode=proxy_mode,
        profile_id=proxy_profile_id,
        custom_url=proxy_url,
        proxy_context=proxy_context,
        fallback_spec=None if session.explicit_direct_proxy else session.active_http_proxy,
    )
    timeout_s = max(1.0, float(resolve_value(cfg.get("timeoutSeconds", 30), scope) or 30))
    follow_redirects = bool(resolve_value(cfg.get("followRedirects", True), scope))
    verify_ssl = bool(resolve_value(cfg.get("verifySsl", True), scope))
    response_type = str(resolve_value(cfg.get("responseType", "auto"), scope) or "auto")
    jmes_expr = str(resolve_value(cfg.get("jmespath", ""), scope) or "").strip()

    t0 = time.perf_counter()
    async with (
        httpx_proxy_url(proxy_spec) as effective_proxy,
        httpx.AsyncClient(
            timeout=timeout_s,
            follow_redirects=follow_redirects,
            verify=verify_ssl,
            proxy=effective_proxy,
        ) as client,
    ):
        resp = await client.request(method, target_url, **req_kwargs)
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    ctype = (resp.headers.get("content-type") or "").lower()
    json_val: Any = None
    text_val = ""
    artifact_meta: dict[str, Any] | None = None

    is_binary_ctype = any(
        tok in ctype for tok in ("image/", "audio/", "video/", "application/pdf", "application/zip", "application/octet-stream")
    ) or "attachment" in (resp.headers.get("content-disposition") or "").lower()

    if response_type == "artifact" or (response_type == "auto" and is_binary_ctype):
        url_name = Path(urlsplit(str(resp.url)).path).name or "download.bin"
        artifact_meta = session.artifacts.save_bytes(resp.content, url_name, mime_type=ctype.split(";")[0].strip() or None)
    elif response_type == "json":
        json_val = resp.json()
        text_val = resp.text
    elif response_type == "text":
        text_val = resp.text
    else:
        if "json" in ctype:
            try:
                json_val = resp.json()
            except ValueError:
                pass
        else:
            stripped = resp.text.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    json_val = resp.json()
                except ValueError:
                    pass
        text_val = resp.text

    data_val: Any = json_val if json_val is not None else (artifact_meta if artifact_meta is not None else text_val)
    if jmes_expr and json_val is not None:
        data_val = jmespath.search(jmes_expr, json_val)

    return {
        "status": resp.status_code,
        "ok": resp.is_success,
        "url": str(resp.url),
        "headers": dict(resp.headers),
        "json": json_val,
        "text": text_val,
        "data": data_val,
        "artifact": artifact_meta,
        "elapsedMs": elapsed_ms,
    }


def _sign_feishu(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _sign_dingtalk(timestamp_ms: str, secret: str) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    return quote_plus(base64.b64encode(digest).decode("utf-8"))


async def exec_net_notify(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
) -> dict[str, Any]:
    if node_manager is None:
        raise RuntimeError("节点管理器不可用，无法读取消息通知配置。")
    cfg = node.config
    profile_id = str(resolve_value(cfg.get("profileId", ""), scope) or "").strip()
    prof = node_manager.resolve_profile("net.notify", profile_id)
    pvals = prof["values"]

    provider = str(pvals.get("provider") or "feishu")
    title = str(resolve_value(cfg.get("title", "GeeFox 通知"), scope) or "GeeFox 通知")
    content = str(resolve_value(cfg.get("content", ""), scope) or "")
    fmt = str(resolve_value(cfg.get("format", "markdown"), scope) or "markdown")
    at_all = bool(resolve_value(cfg.get("atAll", False), scope))
    extra_json = _parse_json_obj(resolve_value(cfg.get("extraJson", "{}"), scope))

    if scope.is_dry_run:
        return {
            "sent": False,
            "provider": provider,
            "status": 0,
            "detail": "Dry-run simulated: live notification blocked",
            "dryRunSimulated": True,
            "blockedSideEffect": "net_notify",
            "preview": {
                "title": title,
                "content": content[:500],
                "format": fmt,
                "atAll": at_all,
            },
        }

    if provider == "smtp":
        host = str(pvals.get("smtpHost") or "").strip()
        port = int(pvals.get("smtpPort") or 465)
        user = str(pvals.get("smtpUser") or "").strip()
        pwd = str(pvals.get("smtpPassword") or "")
        from_addr = str(pvals.get("smtpFrom") or "").strip() or user
        to_addrs = [x.strip() for x in str(pvals.get("smtpTo") or "").split(",") if x.strip()]
        use_tls = bool(pvals.get("smtpUseTls", True))

        def _send_email() -> None:
            msg = EmailMessage()
            msg["Subject"] = title
            msg["From"] = from_addr
            msg["To"] = ", ".join(to_addrs)
            msg.set_content(content)
            if use_tls and port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=15) as srv:
                    srv.login(user, pwd)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=15) as srv:
                    if use_tls:
                        srv.starttls()
                    srv.login(user, pwd)
                    srv.send_message(msg)

        await asyncio.to_thread(_send_email)
        return {"sent": True, "provider": "smtp", "status": 250, "detail": f"已发送邮件至 {', '.join(to_addrs)}"}

    webhook_url = str(pvals.get("webhookUrl") or "").strip()
    secret = str(pvals.get("webhookSecret") or "").strip()
    body: dict[str, Any]
    if provider == "feishu":
        if fmt == "markdown":
            text_line = f"{content}\n<at user_id=\"all\"></at>" if at_all else content
            body = {
                "msg_type": "interactive",
                "card": {
                    "header": {"title": {"tag": "plain_text", "content": title}},
                    "elements": [{"tag": "markdown", "content": text_line}],
                },
            }
        else:
            body = {"msg_type": "text", "content": {"text": f"{title}\n{content}" if title else content}}
        if secret:
            ts = str(int(time.time()))
            body["timestamp"] = ts
            body["sign"] = _sign_feishu(ts, secret)
    elif provider == "dingtalk":
        if fmt == "markdown":
            body = {
                "msgtype": "markdown",
                "markdown": {"title": title, "text": f"### {title}\n\n{content}"},
                "at": {"isAtAll": at_all},
            }
        else:
            body = {
                "msgtype": "text",
                "text": {"content": f"{title}\n{content}" if title else content},
                "at": {"isAtAll": at_all},
            }
        if secret:
            ts_ms = str(int(time.time() * 1000))
            sep = "&" if "?" in webhook_url else "?"
            webhook_url = f"{webhook_url}{sep}timestamp={ts_ms}&sign={_sign_dingtalk(ts_ms, secret)}"
    elif provider == "wecom":
        if fmt == "markdown":
            body = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{content}"}}
        else:
            body = {"msgtype": "text", "text": {"content": f"{title}\n{content}", "mentioned_list": ["@all"] if at_all else []}}
    else:
        body = {"title": title, "content": content, "format": fmt, **extra_json}

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(webhook_url, json=body)
        resp.raise_for_status()
        detail = resp.text[:300]
    return {"sent": True, "provider": provider, "status": resp.status_code, "detail": detail}


async def exec_net_proxy(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    proxy_context: Any = None,
) -> dict[str, Any]:
    from ...browser.proxy import ProxySpec, parse_proxy_url

    cfg = node.config
    action = str(resolve_value(cfg.get("action", "profile"), scope) or "profile").strip().lower()
    proxy_profile_id = str(resolve_value(cfg.get("proxyProfileId", ""), scope) or "").strip() or None
    group_name = str(resolve_value(cfg.get("groupName", ""), scope) or "").strip()
    rotate_strategy = str(resolve_value(cfg.get("rotateStrategy", "round_robin"), scope) or "round_robin").strip().lower()
    proxy_url = str(resolve_value(cfg.get("proxyUrl", ""), scope) or "").strip()
    apply_scope = str(resolve_value(cfg.get("applyScope", "all"), scope) or "all").strip().lower()
    preserve_state = bool(resolve_value(cfg.get("preserveBrowserState", True), scope))
    reopen_url = bool(resolve_value(cfg.get("reopenCurrentUrl", False), scope))
    if "syncGeoFingerprint" in cfg:
        sync_geo = bool(resolve_value(cfg.get("syncGeoFingerprint", True), scope))
    else:
        sync_geo = bool(resolve_value(cfg.get("syncTimezone", False), scope))
    fp_action = str(resolve_value(cfg.get("fingerprintAction", "keep"), scope) or "keep").strip().lower()
    fp_seed_raw = resolve_value(cfg.get("fingerprintSeed", ""), scope)

    target_spec: ProxySpec | None = None
    if action == "direct":
        target_spec = None
    elif action == "profile":
        if not proxy_profile_id:
            raise RuntimeError("请先在「切换代理网络」节点选择目标代理配置。")
        if proxy_context is None:
            raise RuntimeError("当前执行环境未注入代理管理器。")
        prof = proxy_context.resolve_profile(proxy_profile_id)
        if not isinstance(prof, dict):
            raise RuntimeError(f"找不到或未启用代理配置 '{proxy_profile_id}'。")
        target_spec = ProxySpec.from_dict(prof)
    elif action == "custom":
        if not proxy_url:
            raise RuntimeError("自定义代理地址不能为空。")
        target_spec = parse_proxy_url(proxy_url, name="自定义代理")
    elif action == "rotate":
        if proxy_context is None:
            raise RuntimeError("当前执行环境未注入代理管理器。")
        candidates = proxy_context.list_enabled_profiles(group_name or None)
        if not candidates:
            raise RuntimeError(f"代理池中暂无可用启用代理（分组: {group_name or '全部'}）。")
        if rotate_strategy == "random":
            import random
            chosen = random.choice(candidates)
        else:
            bucket = f"{node.id}:{group_name or '*'}"
            idx = session.next_rotation_index(bucket, len(candidates))
            chosen = candidates[idx]
        target_spec = ProxySpec.from_dict(chosen)
    else:
        raise RuntimeError(f"不支持的代理切换动作：{action}")

    is_cloak = getattr(getattr(session, "provider", None), "kind", "") == "cloakbrowser"
    fp_override: dict[str, Any] | None = None
    if is_cloak:
        fp_override = {}
        if fp_action == "rotate_random":
            fp_override["seedMode"] = "random_per_run"
        elif fp_action == "fixed":
            try:
                fp_override["seed"] = int(fp_seed_raw)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"请为「切换代理网络」填写合法整数指纹种子，当前为：{fp_seed_raw!r}") from exc
            fp_override["seedMode"] = "fixed"
        else:
            current_seed = (getattr(session, "active_fingerprint", None) or {}).get("seed")
            if current_seed is not None and not getattr(session, "_cloak_profile_dir", None):
                fp_override["seedMode"] = "fixed"
                fp_override["seed"] = int(current_seed)
        if sync_geo:
            fp_override["geoipMode"] = "auto"

    switch_kwargs: dict[str, Any] = {
        "apply_scope": apply_scope,
        "preserve_state": preserve_state,
        "reopen_url": reopen_url,
        "sync_timezone": sync_geo,
    }
    if is_cloak:
        switch_kwargs["fingerprint_override"] = fp_override
        switch_kwargs["force_geoip_refresh"] = sync_geo

    res = await session.switch_proxy(target_spec, **switch_kwargs)
    return {
        "switched": bool(res.get("switched", True)),
        "action": action,
        "proxyId": str(res.get("id") or ""),
        "proxyName": str(res.get("name") or "直连"),
        "protocol": str(res.get("protocol") or "direct"),
        "exitIp": str(res.get("exitIp") or ""),
        "countryCode": str(res.get("countryCode") or ""),
        "timezone": str(res.get("timezone") or ""),
        "contextRestarted": bool(res.get("contextRestarted", False)),
        "fingerprintSeed": res.get("fingerprintSeed"),
        "locale": str(res.get("locale") or ""),
        "webrtcIp": str(res.get("webrtcIp") or ""),
        "processRestarted": bool(res.get("processRestarted", False)),
    }
