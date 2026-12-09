"""Executors for Category 1: Context & Navigation (`flow.start`, `page.navigate`, `page.network_tap`)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urljoin, urlsplit
from playwright.async_api import Route

from geefox_actuator.browser.session import BrowserSession, matches_url_pattern
from geefox_actuator.engine.resolver import resolve_kv_pairs, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.models.ir import GFlowNode


def resolve_navigation_url(binding: Any, scope: ExecutionScope, base_url: str, *, allow_blank: bool = False) -> str:
    value = resolve_value(binding, scope)
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_blank and (binding is None or (isinstance(binding, str) and not binding.strip())):
            return ""
        raise ValueError(f"URL 绑定未解析出地址: {repr(binding)[:240]}。请检查上游输出和循环当前项。")
    if not isinstance(value, str):
        raise ValueError(f"URL 绑定必须返回字符串，实际返回 {type(value).__name__}。")

    url = value.strip()
    if url.startswith(("/", "./", "../", "?", "#")):
        url = urljoin(base_url, url)
        if urlsplit(url).scheme not in ("http", "https", "file"):
            raise ValueError("相对 URL 缺少可用的来源页面，请使用完整 URL。")
    if not url.startswith(("http://", "https://", "file://", "about:")):
        url = f"https://{url}"
    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https") and not parsed.hostname:
        raise ValueError(f"无效的导航地址: {url[:240]}")
    return url


def _normalize_webrtc_mode(raw: Any) -> str:
    val = str(raw or "inherit").strip().lower()
    if val == "align_proxy":
        return "auto"
    if val == "default":
        return "off"
    if val in ("inherit", "auto", "custom", "off"):
        return val
    return "inherit"


async def exec_flow_start(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    proxy_context: Any = None,
) -> dict[str, Any]:
    cfg = node.config
    browser_mode = str(resolve_value(cfg.get("browserMode", "lazy"), scope) or "lazy").strip()
    vw = int(resolve_value(cfg.get("viewportWidth", 1440), scope) or 1440)
    vh = int(resolve_value(cfg.get("viewportHeight", 900), scope) or 900)
    ua = str(resolve_value(cfg.get("userAgent", ""), scope) or "").strip()
    locale = str(resolve_value(cfg.get("locale", ""), scope) or "").strip()
    tz = str(resolve_value(cfg.get("timezoneId", ""), scope) or "").strip()
    fp_mode = str(resolve_value(cfg.get("fingerprintMode", "inherit"), scope) or "inherit").strip()
    fp_seed_raw = resolve_value(cfg.get("fingerprintSeed", ""), scope)
    fp_platform = str(resolve_value(cfg.get("fingerprintPlatform", "inherit"), scope) or "inherit").strip()
    geoip_mode = str(resolve_value(cfg.get("geoipMode", "inherit"), scope) or "inherit").strip()
    webrtc_mode = _normalize_webrtc_mode(resolve_value(cfg.get("webrtcMode", "inherit"), scope))
    viewport_mode = str(resolve_value(cfg.get("viewportMode", "inherit"), scope) or "inherit").strip()
    humanize_preset = str(resolve_value(cfg.get("humanizePreset", "inherit"), scope) or "inherit").strip().lower()
    proxy_url = str(resolve_value(cfg.get("proxyUrl", ""), scope) or "").strip()
    raw_proxy_mode = resolve_value(cfg.get("proxyMode", "inherit"), scope)
    proxy_mode = str(raw_proxy_mode or "inherit").strip().lower()
    if "proxyMode" not in cfg and proxy_url:
        proxy_mode = "custom"
    proxy_profile_id = str(resolve_value(cfg.get("proxyProfileId", ""), scope) or "").strip() or None
    sync_proxy_tz = bool(resolve_value(cfg.get("syncProxyTimezone", False), scope))

    from ...browser.proxy import ProxySpec, resolve_proxy_spec_from_context

    proxy_spec: ProxySpec | None = None
    proxy_timezone = ""
    effective_mode = proxy_mode

    default_override = getattr(proxy_context, "default_override", None) if proxy_context is not None else None
    if isinstance(default_override, dict) and default_override:
        if default_override.get("direct"):
            effective_mode = "direct"
            proxy_spec = None
        else:
            proxy_spec = ProxySpec.from_dict(default_override)
            effective_mode = "profile"
            proxy_timezone = str(default_override.get("timezone") or "").strip()
    elif proxy_mode == "direct":
        proxy_spec = None
    elif proxy_mode in ("profile", "custom"):
        if proxy_mode == "profile" and proxy_context is not None:
            prof_dict = proxy_context.resolve_profile(proxy_profile_id)
            if isinstance(prof_dict, dict):
                proxy_spec = ProxySpec.from_dict(prof_dict)
                proxy_timezone = str(prof_dict.get("timezone") or "").strip()
        else:
            proxy_spec = resolve_proxy_spec_from_context(
                mode=proxy_mode,
                profile_id=proxy_profile_id,
                custom_url=proxy_url,
                proxy_context=proxy_context,
            )
    else:
        # Plan A inherit: stay direct unless caller explicitly injected fallback
        proxy_spec = None

    if sync_proxy_tz and proxy_timezone:
        tz = proxy_timezone

    is_cloak = getattr(getattr(session, "provider", None), "kind", "") == "cloakbrowser"

    if browser_mode == "none":
        session.active_http_proxy = proxy_spec
        session.active_browser_proxy = None
        session.explicit_direct_proxy = effective_mode == "direct"
        session.set_browser_disabled(True)
        return {
            "startedAt": utc_now_iso(),
            "viewport": {"width": vw, "height": vh},
            "browserMode": "none",
            "proxyMode": effective_mode,
            "proxyLabel": proxy_spec.display_label if proxy_spec else "direct",
            "fingerprint": None,
        }

    if humanize_preset in ("off", "default", "careful"):
        session.humanize_preset = humanize_preset
    else:
        session.humanize_preset = None

    ctx_opts: dict[str, Any] = {
        "viewport": {"width": vw, "height": vh},
    }
    if is_cloak:
        fp_override: dict[str, Any] = {}
        if humanize_preset in ("off", "default", "careful"):
            fp_override["humanizePreset"] = humanize_preset
        if fp_mode != "inherit":
            fp_override["seedMode"] = fp_mode
        if fp_mode == "fixed" and fp_seed_raw not in (None, ""):
            try:
                fp_override["seed"] = int(fp_seed_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"CloakBrowser 固定指纹种子必须是数字，当前为：{fp_seed_raw!r}") from exc
        if fp_platform != "inherit":
            fp_override["platform"] = fp_platform
        if sync_proxy_tz and geoip_mode == "inherit":
            fp_override["geoipMode"] = "auto"
        elif geoip_mode != "inherit":
            fp_override["geoipMode"] = geoip_mode
        if webrtc_mode != "inherit":
            fp_override["webrtcMode"] = webrtc_mode
        if viewport_mode != "inherit":
            fp_override["viewportMode"] = viewport_mode

        geoip_wins = proxy_spec is not None and (
            sync_proxy_tz or fp_override.get("geoipMode") == "auto"
        )
        if locale and not geoip_wins:
            ctx_opts["locale"] = locale
        if tz and not geoip_wins:
            ctx_opts["timezone_id"] = tz
        session.pending_fingerprint_config = fp_override or None
    else:
        fp_override = {}
        if locale:
            ctx_opts["locale"] = locale
        if tz:
            ctx_opts["timezone_id"] = tz

    if ua:
        ctx_opts["user_agent"] = ua

    prev_browser_proxy = session.active_browser_proxy
    prev_explicit_direct = session.explicit_direct_proxy
    session.active_http_proxy = proxy_spec
    session.active_browser_proxy = proxy_spec
    session.explicit_direct_proxy = effective_mode == "direct"
    if proxy_spec is not None:
        pw_proxy = await session.resolve_playwright_proxy(proxy_spec)
        if pw_proxy:
            ctx_opts["proxy"] = pw_proxy
    elif effective_mode == "direct":
        ctx_opts["proxy"] = None

    headers = {k: str(v) for k, v in resolve_kv_pairs(cfg.get("extraHeaders", []), scope).items()}
    if ua and "User-Agent" not in headers:
        headers["User-Agent"] = ua

    cookies_list: list[dict[str, Any]] = []
    cookies_raw = resolve_value(cfg.get("cookiesJson", ""), scope)
    if cookies_raw:
        parsed_cookies = json.loads(cookies_raw) if isinstance(cookies_raw, str) else cookies_raw
        if isinstance(parsed_cookies, list) and parsed_cookies:
            cookies_list = parsed_cookies

    blocked_types = resolve_value(cfg.get("blockResources", []), scope) or []
    blocked_set = {str(t) for t in blocked_types} if isinstance(blocked_types, list) else set()

    session.configure_browser_launch(
        ctx_opts=ctx_opts,
        headers=headers,
        cookies=cookies_list,
        blocked_types=blocked_set,
        viewport={"width": vw, "height": vh},
    )
    proxy_changed = (prev_browser_proxy != proxy_spec) or (
        prev_explicit_direct != (effective_mode == "direct")
    )

    cloak_needs_restart = False
    if is_cloak and session.is_started:
        active_fp = session.active_fingerprint or {}
        base_fp = getattr(session.provider, "fingerprint_config", None) or {}
        effective_seed_mode = fp_override.get("seedMode") or active_fp.get("seedMode") or base_fp.get("seedMode")
        if effective_seed_mode == "random_per_run":
            cloak_needs_restart = True
        elif fp_override.get("seed") is not None and fp_override.get("seed") != active_fp.get("seed"):
            cloak_needs_restart = True
        elif fp_override.get("platform") and fp_override.get("platform") not in ("inherit", "auto", active_fp.get("platform")):
            cloak_needs_restart = True
        elif fp_override.get("viewportMode") and fp_override.get("viewportMode") != active_fp.get("viewportMode"):
            cloak_needs_restart = True
        elif fp_override.get("geoipMode") and fp_override.get("geoipMode") != active_fp.get("geoipMode"):
            cloak_needs_restart = True

    if session.is_started and proxy_changed:
        switch_kwargs: dict[str, Any] = {
            "apply_scope": "all",
            "preserve_state": False,
            "reopen_url": False,
            "sync_timezone": sync_proxy_tz or (is_cloak and fp_override.get("geoipMode") == "auto"),
        }
        if is_cloak:
            switch_kwargs["fingerprint_override"] = fp_override
            switch_kwargs["force_geoip_refresh"] = bool(
                sync_proxy_tz or fp_override.get("geoipMode") == "auto"
            )
        await session.switch_proxy(proxy_spec, **switch_kwargs)
        session.explicit_direct_proxy = effective_mode == "direct"
    elif session.is_started and is_cloak and cloak_needs_restart:
        await session.recreate_cloak_identity(
            fingerprint_override=fp_override,
            force_geoip_refresh=bool(sync_proxy_tz or fp_override.get("geoipMode") == "auto"),
            preserve_state=False,
            reopen_url=False,
            clear_bound_profile=True,
        )
    elif browser_mode == "eager" or session.is_started:
        await session.ensure_started(**ctx_opts)

    return {
        "startedAt": utc_now_iso(),
        "viewport": {"width": vw, "height": vh},
        "browserMode": browser_mode,
        "proxyMode": effective_mode,
        "proxyLabel": proxy_spec.display_label if proxy_spec else "direct",
        "fingerprint": getattr(session, "active_fingerprint", None),
    }


async def exec_page_navigate(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    action = str(resolve_value(cfg.get("action", "goto"), scope) or "goto")
    wait_until = str(resolve_value(cfg.get("waitUntil", "domcontentloaded"), scope) or "domcontentloaded")
    timeout = node.policy.timeoutMs
    capture_pattern = str(resolve_value(cfg.get("captureResponsePattern", ""), scope) or "").strip()

    captured_payload: Any = None
    status_code = 200

    async def _do_nav() -> Any:
        if action == "reload":
            return await page.reload(wait_until=wait_until, timeout=timeout)  # type: ignore[arg-type]
        if action == "goBack":
            return await page.go_back(wait_until=wait_until, timeout=timeout)  # type: ignore[arg-type]
        if action == "goForward":
            return await page.go_forward(wait_until=wait_until, timeout=timeout)  # type: ignore[arg-type]

        raw_url = resolve_navigation_url(cfg.get("url", ""), scope, page.url)
        referer = str(resolve_value(cfg.get("referer", ""), scope) or "").strip()
        nav_kwargs: dict[str, Any] = {"wait_until": wait_until, "timeout": timeout}
        if referer:
            nav_kwargs["referer"] = referer
        return await page.goto(raw_url, **nav_kwargs)

    if capture_pattern:
        async with page.expect_response(
            lambda r: matches_url_pattern(r.url, capture_pattern),
            timeout=timeout,
        ) as resp_info:
            nav_resp = await _do_nav()
        api_resp = await resp_info.value
        try:
            captured_payload = await api_resp.json()
        except Exception:
            captured_payload = await api_resp.text()
    else:
        nav_resp = await _do_nav()

    if nav_resp is not None:
        status_code = nav_resp.status

    return {
        "url": page.url,
        "title": await page.title(),
        "status": status_code,
        "capturedResponse": captured_payload,
    }


async def exec_page_network_tap(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    mode = str(resolve_value(cfg.get("mode", "bufferResponses"), scope) or "bufferResponses")
    url_pattern = str(resolve_value(cfg.get("urlPattern", ""), scope) or "").strip()
    tap_name = str(resolve_value(cfg.get("tapName", node.slug), scope) or node.slug).strip()

    if not url_pattern:
        raise ValueError("page.network_tap requires 'urlPattern'.")

    if mode == "bufferResponses":
        session.register_network_tap(tap_name, url_pattern)
        return {"tapName": tap_name, "urlPattern": url_pattern}

    mock_status = int(resolve_value(cfg.get("mockStatus", 200), scope) or 200)
    mock_body = resolve_value(cfg.get("mockBody", "{}"), scope)
    if isinstance(mock_body, (dict, list)):
        mock_body_str = json.dumps(mock_body, ensure_ascii=False)
    else:
        mock_body_str = str(mock_body or "")
    extra_headers = resolve_kv_pairs(cfg.get("headers", []), scope)

    async def _route_handler(route: Route) -> None:
        if not matches_url_pattern(route.request.url, url_pattern):
            await route.continue_()
            return
        if mode == "abort":
            await route.abort()
        elif mode == "mock":
            await route.fulfill(
                status=mock_status,
                body=mock_body_str,
                headers={"content-type": "application/json; charset=utf-8"},
            )
        elif mode == "injectHeaders":
            merged = {**route.request.headers, **{k: str(v) for k, v in extra_headers.items()}}
            await route.continue_(headers=merged)
        else:
            await route.continue_()

    await page.context.route("**/*", _route_handler)
    return {"tapName": tap_name, "urlPattern": url_pattern}
async def exec_page_emulate(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    operation = resolve_value(cfg.get("operation", "viewport"), scope)
    if operation == "viewport":
        width = int(resolve_value(cfg.get("width", 1280), scope))
        height = int(resolve_value(cfg.get("height", 800), scope))
        if not (1 <= width <= 4096 and 1 <= height <= 4096):
            raise ValueError("视口宽高必须在 1–4096 像素之间。")
        await page.set_viewport_size({"width": width, "height": height})
    elif operation == "media":
        media = resolve_value(cfg.get("media", "null"), scope)
        color_scheme = resolve_value(cfg.get("colorScheme", "null"), scope)
        reduced_motion = resolve_value(cfg.get("reducedMotion", "null"), scope)
        await page.emulate_media(media=media, color_scheme=color_scheme, reduced_motion=reduced_motion)
    else:
        raise ValueError(f"未知的页面模拟操作: {operation!r}")

    return await page.evaluate("""() => ({
        width: window.innerWidth,
        height: window.innerHeight,
        colorScheme: matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
        media: matchMedia('print').matches ? 'print' : 'screen',
        reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches
    })""")


async def exec_page_storage(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    kind = resolve_value(cfg.get("storage", "localStorage"), scope)
    operation = resolve_value(cfg.get("operation", "get"), scope)
    key = str(resolve_value(cfg.get("key", ""), scope) or "")
    if kind not in ("localStorage", "sessionStorage") or operation not in ("get", "set", "remove"):
        raise ValueError("无效的存储类型或操作。")
    if not key:
        raise ValueError("请选择要读取或更新的存储键。")
    value = resolve_value(cfg.get("value", ""), scope) if operation == "set" else None
    if operation == "set" and value is not None and not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return await page.evaluate(
        """({ kind, operation, key, value }) => {
            const storage = window[kind];
            if (operation === 'set') storage.setItem(key, value ?? '');
            if (operation === 'remove') storage.removeItem(key);
            const current = storage.getItem(key);
            return { key, value: current, found: current !== null };
        }""",
        {"kind": kind, "operation": operation, "key": key, "value": value},
    )

