"""Executors & engine-gate helpers for CloakBrowser extension nodes (`cloak.*`)."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import random
import time
from typing import Any

from geefox_actuator.browser.fingerprint import SEED_MAX, SEED_MIN
from geefox_actuator.browser.geoip import GeoIpResult, resolve_geoip
from geefox_actuator.browser.humanize import (
    human_browse_warmup,
    human_click_locator,
    human_hover_locator,
    human_scroll,
    human_type_locator,
    resolve_effective_platform,
    resolve_session_humanize_preset,
    silent_sleep,
)
from geefox_actuator.browser.locator import resolve_smart_locator
from geefox_actuator.browser.profile_vault import CloakProfileVault
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode, GFlowWorkflow

CLOAK_ENGINE_REQUIRED_CODE = "CLOAK_ENGINE_REQUIRED"


def normalize_webrtc_mode(raw: Any) -> str:
    val = str(raw or "inherit").strip().lower()
    if val == "align_proxy":
        return "auto"
    if val == "default":
        return "off"
    if val in ("inherit", "auto", "custom", "off"):
        return val
    return "inherit"


def node_requires_cloak_engine(node: GFlowNode, node_manager: Any = None) -> bool:
    if node.type.startswith("cloak."):
        return True
    if node_manager is not None and hasattr(node_manager, "node_package_id"):
        try:
            pkg_id = node_manager.node_package_id(node.type)
            if pkg_id == "builtin.cloakbrowser":
                return True
        except Exception:
            pass
    return False


def find_cloak_nodes(
    workflow: GFlowWorkflow,
    target_ids: set[str] | None = None,
    node_manager: Any = None,
) -> list[GFlowNode]:
    found: list[GFlowNode] = []
    for node in workflow.nodes:
        if node.disabled:
            continue
        if target_ids is not None and node.id not in target_ids:
            continue
        if node_requires_cloak_engine(node, node_manager):
            found.append(node)
    return found


def ensure_cloak_engine(
    workflow: GFlowWorkflow,
    provider_kind: str | None,
    node_manager: Any = None,
    target_ids: set[str] | None = None,
) -> None:
    """Gate 2: hard-intercept non-CloakBrowser engines when enabled `cloak.*` nodes exist."""
    if provider_kind == "cloakbrowser":
        return
    cloak_nodes = find_cloak_nodes(workflow, target_ids=target_ids, node_manager=node_manager)
    if not cloak_nodes:
        return
    summary = "、".join(f"「{n.label}」({n.type})" for n in cloak_nodes[:3])
    if len(cloak_nodes) > 3:
        summary += f" 等 {len(cloak_nodes)} 个节点"
    raise ValueError(
        f"[{CLOAK_ENGINE_REQUIRED_CODE}] 当前流程包含 CloakBrowser 专用指纹节点（{summary}），"
        "必须手动将运行环境切换为「CloakBrowser」后才可执行。请在「运行环境」或运行设置中手动切换引擎。"
    )


def assert_cloak_provider(session: BrowserSession, node_label: str = "") -> None:
    if getattr(session.provider, "kind", "") == "cloakbrowser":
        return
    prefix = f"节点「{node_label}」" if node_label else "该节点"
    raise ValueError(
        f"[{CLOAK_ENGINE_REQUIRED_CODE}] {prefix} 依赖 CloakBrowser 引擎，当前浏览器并非 CloakBrowser；"
        "请在「运行环境」中手动切换至 CloakBrowser 后重试。"
    )


def resolve_cloak_vault(session: BrowserSession, node_manager: Any = None) -> CloakProfileVault:
    if node_manager is not None and hasattr(node_manager, "get_cloak_vault"):
        return node_manager.get_cloak_vault()
    provider_data = getattr(session.provider, "data_dir", None)
    if provider_data is not None:
        return CloakProfileVault(Path(provider_data) / "cloak-profiles")
    return CloakProfileVault(session.artifacts.root_dir.parent / "cloak-profiles")


def _parse_optional_seed(raw: Any, label: str = "指纹种子") -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label}必须是 {SEED_MIN} 到 {SEED_MAX} 之间的整数，当前为：{raw!r}") from exc
    if val < SEED_MIN or val > SEED_MAX:
        raise ValueError(f"{label}必须在 {SEED_MIN} 到 {SEED_MAX} 之间，当前为：{val}")
    return val


def parse_swarm_string_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("[") and text.endswith("]"):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except ValueError:
            pass
    parts: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        for chunk in line.split(","):
            val = chunk.strip()
            if val:
                parts.append(val)
    return parts


def parse_swarm_seeds(raw: Any) -> list[int]:
    tokens = parse_swarm_string_list(raw)
    return [_parse_optional_seed(tok, "多指纹种子列表项") for tok in tokens]


_ROTATE_PLATFORMS = ("windows", "macos", "linux")


def resolve_swarm_platform(platform_cfg: str, index: int) -> str | None:
    clean = str(platform_cfg or "inherit").strip().lower()
    if clean == "rotate_os":
        return _ROTATE_PLATFORMS[index % len(_ROTATE_PLATFORMS)]
    if clean in _ROTATE_PLATFORMS:
        return clean
    return None


def resolve_swarm_concurrency_cap(node_manager: Any = None) -> int:
    raw = 4
    if node_manager is not None and hasattr(node_manager, "get_cloak_settings"):
        try:
            settings = node_manager.get_cloak_settings()
            if isinstance(settings, dict) and settings.get("maxConcurrentInstances") is not None:
                raw = int(settings["maxConcurrentInstances"])
        except Exception:
            raw = 4
    return max(1, min(16, raw))


async def exec_cloak_identity_switch(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    proxy_context: Any = None,
) -> dict[str, Any]:
    assert_cloak_provider(session, node.label)
    cfg = node.config
    mode = str(resolve_value(cfg.get("mode", "random"), scope) or "random").strip().lower()
    seed_raw = resolve_value(cfg.get("seed", ""), scope)
    profile_name = str(resolve_value(cfg.get("profileName", ""), scope) or "").strip()
    platform = str(resolve_value(cfg.get("platform", "inherit"), scope) or "inherit").strip().lower()
    hw_conc = int(resolve_value(cfg.get("hardwareConcurrency", 0), scope) or 0)
    gpu_vendor = str(resolve_value(cfg.get("gpuVendor", ""), scope) or "").strip()
    gpu_renderer = str(resolve_value(cfg.get("gpuRenderer", ""), scope) or "").strip()
    geoip_mode = str(resolve_value(cfg.get("geoipMode", "inherit"), scope) or "inherit").strip().lower()
    webrtc_mode = normalize_webrtc_mode(resolve_value(cfg.get("webrtcMode", "inherit"), scope))
    viewport_mode = str(resolve_value(cfg.get("viewportMode", "inherit"), scope) or "inherit").strip().lower()
    refresh_geoip = bool(resolve_value(cfg.get("refreshGeoip", True), scope))
    preserve_state = bool(resolve_value(cfg.get("preserveBrowserState", False), scope))
    reopen_url = bool(resolve_value(cfg.get("reopenCurrentUrl", False), scope))

    fp_override: dict[str, Any] = {}
    if platform != "inherit":
        fp_override["platform"] = platform
    if hw_conc > 0:
        fp_override["hardwareConcurrency"] = hw_conc
    if gpu_vendor:
        fp_override["gpuVendor"] = gpu_vendor
    if gpu_renderer:
        fp_override["gpuRenderer"] = gpu_renderer
    if geoip_mode != "inherit":
        fp_override["geoipMode"] = geoip_mode
    if webrtc_mode != "inherit":
        fp_override["webrtcMode"] = webrtc_mode
    if viewport_mode != "inherit":
        fp_override["viewportMode"] = viewport_mode

    custom_profile_dir: Path | None = None
    clear_bound_profile = False
    resolved_profile_name: str | None = None

    if mode == "random":
        fp_override["seedMode"] = "random_per_run"
        clear_bound_profile = True
    elif mode == "fixed":
        seed_val = _parse_optional_seed(seed_raw, "目标指纹种子")
        fp_override["seedMode"] = "fixed"
        fp_override["seed"] = seed_val
        clear_bound_profile = True
    elif mode == "profile":
        if not profile_name:
            raise ValueError("选择「命名指纹档案 (Profile Vault)」模式时必须填写档案名称。")
        vault = resolve_cloak_vault(session, node_manager)
        prof = vault.get_or_create_profile(
            profile_name,
            platform=platform if platform in ("windows", "macos", "linux") else "inherit",
        )
        vault.touch_profile(prof["slug"])
        custom_profile_dir = Path(prof["path"]).resolve()
        resolved_profile_name = prof["name"]
        fp_override["seedMode"] = "profile_persistent"
        if platform == "inherit" and prof.get("platform") in ("windows", "macos", "linux"):
            fp_override["platform"] = prof["platform"]
    elif mode == "refresh_geoip":
        refresh_geoip = True
        active_fp = session.active_fingerprint or {}
        if session._cloak_profile_dir is None and active_fp.get("seed") is not None:  # noqa: SLF001
            fp_override["seedMode"] = "fixed"
            fp_override["seed"] = int(active_fp["seed"])
    else:
        raise ValueError(f"不支持的身份切换模式：{mode}")

    res = await session.recreate_cloak_identity(
        fingerprint_override=fp_override,
        force_geoip_refresh=refresh_geoip,
        preserve_state=preserve_state,
        reopen_url=reopen_url,
        custom_profile_dir=custom_profile_dir,
        profile_name=resolved_profile_name,
        clear_bound_profile=clear_bound_profile,
    )
    fp = res.get("fingerprint") or session.active_fingerprint or {}
    return {
        "switched": True,
        "mode": mode,
        "seed": fp.get("seed"),
        "platform": fp.get("platform") or "",
        "profileName": fp.get("profileName") or resolved_profile_name or "",
        "timezone": fp.get("timezone") or "",
        "locale": fp.get("locale") or "",
        "webrtcIp": fp.get("webrtcIp") or "",
        "exitIp": fp.get("exitIp") or "",
        "countryCode": fp.get("countryCode") or "",
        "processRestarted": bool(res.get("processRestarted", False)),
    }


_FINGERPRINT_PROBE_JS = r"""
async (opts) => {
  const out = {
    webdriver: navigator.webdriver,
    userAgent: navigator.userAgent || "",
    platform: navigator.platform || "",
    languages: Array.isArray(navigator.languages) ? Array.from(navigator.languages) : [navigator.language || ""],
    timezone: "",
    hardwareConcurrency: navigator.hardwareConcurrency || 0,
    deviceMemory: navigator.deviceMemory || 0,
    webglVendor: "",
    webglRenderer: "",
    canvasHash: "",
    viewport: {
      innerWidth: window.innerWidth,
      innerHeight: window.innerHeight,
      outerWidth: window.outerWidth,
      outerHeight: window.outerHeight,
      screenWidth: screen.width,
      screenHeight: screen.height,
    },
    webrtcLeakedIps: [],
  };

  try {
    out.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch (e) {}

  try {
    const c = document.createElement("canvas");
    const gl = c.getContext("webgl") || c.getContext("experimental-webgl");
    if (gl) {
      const dbg = gl.getExtension("WEBGL_debug_renderer_info");
      if (dbg) {
        out.webglVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) || "";
        out.webglRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || "";
      } else {
        out.webglVendor = gl.getParameter(gl.VENDOR) || "";
        out.webglRenderer = gl.getParameter(gl.RENDERER) || "";
      }
    }
  } catch (e) {}

  try {
    const c = document.createElement("canvas");
    c.width = 220;
    c.height = 48;
    const ctx = c.getContext("2d");
    if (ctx) {
      ctx.textBaseline = "top";
      ctx.font = "14px 'Arial'";
      ctx.fillStyle = "#f60";
      ctx.fillRect(10, 4, 80, 22);
      ctx.fillStyle = "#069";
      ctx.fillText("GeeFox Cloak Probe 146", 4, 6);
      const raw = c.toDataURL();
      let h = 2166136261;
      for (let i = 0; i < raw.length; i++) {
        h ^= raw.charCodeAt(i);
        h = Math.imul(h, 16777619);
      }
      out.canvasHash = (h >>> 0).toString(16).padStart(8, "0");
    }
  } catch (e) {}

  if (opts && opts.checkWebRtc && typeof RTCPeerConnection === "function") {
    try {
      out.webrtcLeakedIps = await new Promise((resolve) => {
        const ips = new Set();
        let done = false;
        let pc = null;
        const finish = () => {
          if (done) return;
          done = true;
          try { pc && pc.close(); } catch (e) {}
          resolve(Array.from(ips));
        };
        const timer = setTimeout(finish, 800);
        try {
          pc = new RTCPeerConnection({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] });
          pc.createDataChannel("gf");
          pc.onicecandidate = (evt) => {
            if (!evt || !evt.candidate) {
              clearTimeout(timer);
              finish();
              return;
            }
            const cand = evt.candidate.candidate || "";
            const m = cand.match(/\b(\d{1,3}(?:\.\d{1,3}){3})\b/);
            if (m && m[1]) ips.add(m[1]);
          };
          pc.createOffer().then((offer) => pc.setLocalDescription(offer)).catch(() => {
            clearTimeout(timer);
            finish();
          });
        } catch (e) {
          clearTimeout(timer);
          finish();
        }
      });
    } catch (e) {}
  }
  return out;
}
"""


def _is_public_ipv4(raw_ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw_ip.strip())
        return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified)
    except ValueError:
        return False


async def exec_cloak_fingerprint_probe(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    proxy_context: Any = None,
) -> dict[str, Any]:
    assert_cloak_provider(session, node.label)
    cfg = node.config
    check_exit_ip = bool(resolve_value(cfg.get("checkExitIp", True), scope))
    check_webrtc = bool(resolve_value(cfg.get("checkWebRtcLeak", True), scope))
    fail_on_mismatch = bool(resolve_value(cfg.get("failOnMismatch", False), scope))

    page = await session.ensure_started()
    probe = await page.evaluate(_FINGERPRINT_PROBE_JS, {"checkWebRtc": check_webrtc})
    if not isinstance(probe, dict):
        probe = {}

    active_fp = session.active_fingerprint or {}
    geo_res = GeoIpResult()
    if check_exit_ip:
        data_dir = getattr(session.provider, "data_dir", None)
        if data_dir is None and node_manager is not None:
            data_dir = getattr(node_manager, "vault_base_dir", None)
        px_url = None
        if session.active_browser_proxy is None and getattr(session.provider, "proxy_url", None):
            px_url = str(session.provider.proxy_url).strip() or None
        geo_res = await resolve_geoip(
            session.active_browser_proxy,
            proxy_url=px_url,
            data_dir=data_dir,
            force_refresh=True,
            timeout_seconds=4.5,
        )

    exit_ip = geo_res.exit_ip or str(active_fp.get("exitIp") or "")
    country_code = geo_res.country_code or str(active_fp.get("countryCode") or "")
    ip_timezone = geo_res.timezone or str(active_fp.get("timezone") or "")
    browser_tz = str(probe.get("timezone") or "")
    webgl_renderer = str(probe.get("webglRenderer") or "")
    leaked_ips = [str(x) for x in (probe.get("webrtcLeakedIps") or []) if x]

    warnings: list[str] = []
    if probe.get("webdriver") is True:
        warnings.append("检测到 navigator.webdriver = true（反自动化隔离异常）")
    if "swiftshader" in webgl_renderer.lower():
        warnings.append(f"WebGL 渲染器回退到软件渲染 ({webgl_renderer})")
    if ip_timezone and browser_tz and active_fp.get("geoipMode") != "off" and ip_timezone != browser_tz:
        warnings.append(f"时区不一致：浏览器={browser_tz}，出口 IP={ip_timezone}")

    if leaked_ips:
        expected_webrtc = str(active_fp.get("webrtcIp") or exit_ip or "").strip()
        for ip_item in leaked_ips:
            if _is_public_ipv4(ip_item) and expected_webrtc and ip_item != expected_webrtc:
                warnings.append(f"WebRTC 公网 IP 与代理出口不一致（探测到 {ip_item}，出口 {expected_webrtc}）")
                break

    consistent = len(warnings) == 0
    if fail_on_mismatch and not consistent:
        raise ValueError(f"CloakBrowser 指纹一致性自检失败：{'；'.join(warnings)}")

    return {
        "seed": active_fp.get("seed"),
        "platform": str(probe.get("platform") or active_fp.get("platform") or ""),
        "webdriver": probe.get("webdriver"),
        "userAgent": str(probe.get("userAgent") or ""),
        "languages": list(probe.get("languages") or []),
        "timezone": browser_tz,
        "hardwareConcurrency": probe.get("hardwareConcurrency"),
        "deviceMemory": probe.get("deviceMemory"),
        "webglVendor": str(probe.get("webglVendor") or ""),
        "webglRenderer": webgl_renderer,
        "canvasHash": str(probe.get("canvasHash") or ""),
        "viewport": probe.get("viewport") or {},
        "webrtcLeakedIps": leaked_ips,
        "exitIp": exit_ip,
        "countryCode": country_code,
        "ipTimezone": ip_timezone,
        "ipGeoConsistent": consistent,
        "warnings": warnings,
    }


def _resolve_int_param(raw: Any, scope: ExecutionScope, *, default: int) -> int:
    val = resolve_value(raw, scope)
    if val is None or val == "":
        return default
    return int(val)


def _resolve_float_param(raw: Any, scope: ExecutionScope, *, default: float) -> float:
    val = resolve_value(raw, scope)
    if val is None or val == "":
        return default
    return float(val)


async def exec_cloak_human_action(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    *,
    node_manager: Any = None,
    proxy_context: Any = None,
) -> dict[str, Any]:
    """Execute CloakBrowser advanced human behavior (`browse_warmup`, `silent_wait`, `human_*`)."""
    assert_cloak_provider(session, node.label)
    cfg = node.config
    timeout = node.policy.timeoutMs
    action = str(resolve_value(cfg.get("action", "browse_warmup"), scope) or "browse_warmup").strip().lower()
    preset = resolve_session_humanize_preset(
        session,
        resolve_value(cfg.get("preset", "inherit"), scope),
        fallback_if_off="default",
    )
    platform = resolve_effective_platform(session)

    if action == "silent_wait":
        min_ms = max(0, _resolve_int_param(cfg.get("minMs", 800), scope, default=800))
        max_ms = max(min_ms, _resolve_int_param(cfg.get("maxMs", 2200), scope, default=max(min_ms, 2200)))
        elapsed_ms = await silent_sleep(min_ms, max_ms)
        return {
            "action": "silent_wait",
            "preset": preset,
            "platform": platform,
            "elapsedMs": elapsed_ms,
            "cdpSilent": True,
            "details": {"minMs": min_ms, "maxMs": max_ms},
        }

    page = await session.ensure_started()
    t0 = time.perf_counter()

    if action == "browse_warmup":
        min_ms = max(250, _resolve_int_param(cfg.get("minMs", 1500), scope, default=1500))
        max_ms = max(min_ms, _resolve_int_param(cfg.get("maxMs", 3200), scope, default=max(min_ms, 3200)))
        duration_ms = random.randint(min_ms, max_ms)
        scroll_rounds = max(0, _resolve_int_param(cfg.get("scrollRounds", 2), scope, default=2))
        mouse_wander = bool(resolve_value(cfg.get("mouseWander", True), scope))
        details = await human_browse_warmup(
            page,
            duration_ms=duration_ms,
            scroll_rounds=scroll_rounds,
            mouse_wander=mouse_wander,
            preset=preset,
            platform=platform,
        )
        return {
            "action": "browse_warmup",
            "preset": preset,
            "platform": platform,
            "elapsedMs": details.get("elapsedMs", round((time.perf_counter() - t0) * 1000.0, 1)),
            "cdpSilent": False,
            "details": details,
        }

    if action == "human_click":
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
        button = str(resolve_value(cfg.get("button", "left"), scope) or "left")
        click_count = max(1, _resolve_int_param(cfg.get("clickCount", 1), scope, default=1))
        details = await human_click_locator(
            page,
            loc,
            button=button,
            click_count=click_count,
            scroll_into_view=True,
            timeout=timeout,
            preset=preset,
            platform=platform,
        )
        return {
            "action": "human_click",
            "preset": preset,
            "platform": platform,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "cdpSilent": False,
            "details": details,
        }

    if action == "human_hover":
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
        details = await human_hover_locator(
            page,
            loc,
            timeout=timeout,
            preset=preset,
            platform=platform,
        )
        return {
            "action": "human_hover",
            "preset": preset,
            "platform": platform,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "cdpSilent": False,
            "details": details,
        }

    if action == "human_type":
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
        text = str(resolve_value(cfg.get("text", ""), scope) or "")
        clear_first = bool(resolve_value(cfg.get("clearFirst", True), scope))
        allow_typos = bool(resolve_value(cfg.get("allowTypos", True), scope))
        press_enter = bool(resolve_value(cfg.get("pressEnterAfter", False), scope))
        details = await human_type_locator(
            page,
            loc,
            text,
            clear_first=clear_first,
            allow_typos=allow_typos,
            press_enter=press_enter,
            timeout=timeout,
            preset=preset,
            platform=platform,
        )
        return {
            "action": "human_type",
            "preset": preset,
            "platform": platform,
            "elapsedMs": details.get("elapsedMs", round((time.perf_counter() - t0) * 1000.0, 1)),
            "cdpSilent": False,
            "details": details,
        }

    if action == "human_scroll":
        delta_x = _resolve_float_param(cfg.get("deltaX", 0), scope, default=0.0)
        delta_y = _resolve_float_param(cfg.get("deltaY", 600), scope, default=600.0)
        details = await human_scroll(
            page,
            delta_x,
            delta_y,
            preset=preset,
            platform=platform,
        )
        return {
            "action": "human_scroll",
            "preset": preset,
            "platform": platform,
            "elapsedMs": details.get("elapsedMs", round((time.perf_counter() - t0) * 1000.0, 1)),
            "cdpSilent": False,
            "details": details,
        }

    raise ValueError(f"不支持的高阶拟人动作：{action}")
