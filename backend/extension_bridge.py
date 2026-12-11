"""Virtual CDP multiplexer and WebSocket bridge for the GeeFox browser extension."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hmac
import html
import json
import logging
from pathlib import Path
import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from playwright.async_api import Browser, BrowserContext, Playwright, async_playwright
import websockets

from geefox_actuator.browser.provider import BrowserProvider

from backend.runtime_providers import (
    discover_user_browser_profiles,
    launch_user_browser_for_wake,
    resolve_user_browser_executable,
)

logger = logging.getLogger(__name__)


def resolve_extension_dir() -> Path:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "extension",
        here.parents[1].parent / "extension",
        here.parents[2] / "extension",
        here.parents[2] / "geefox-extension",
    ]
    for candidate in candidates:
        if (candidate / "manifest.json").is_file():
            return candidate.resolve()
    return candidates[-1].resolve()


def _resolve_wake_lang(lang: str | None = None, accept_language: str | None = None) -> str:
    explicit = str(lang or "").strip().lower()
    if explicit.startswith("en"):
        return "en-US"
    if explicit.startswith("zh"):
        return "zh-CN"
    for part in str(accept_language or "").split(","):
        tag = part.split(";", 1)[0].strip().lower()
        if not tag:
            continue
        if tag.startswith("zh"):
            return "zh-CN"
        return "en-US"
    return "zh-CN"


def normalize_extension_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    target_browser = str(src.get("targetBrowser") or "auto").strip().lower()
    if target_browser not in ("auto", "chrome", "edge"):
        target_browser = "auto"
    profile_dir = str(src.get("profileDirectory") or "").strip()
    tab_open_mode = str(src.get("tabOpenMode") or "background").strip().lower()
    if tab_open_mode not in ("background", "foreground", "authorized_first"):
        tab_open_mode = "background"
    return {
        "targetBrowser": target_browser,
        "profileDirectory": profile_dir,
        "tabOpenMode": tab_open_mode,
    }


@dataclass(slots=True)
class _SessionBinding:
    tab_id: int
    target_id: str
    child_session_id: str | None = None
    is_primary: bool = False


class VirtualCDPServer:
    """Per-provider ephemeral CDP WebSocket server bridging Playwright to ExtensionClient."""

    def __init__(
        self,
        client: ExtensionClient,
        *,
        tab_open_mode: str = "background",
    ) -> None:
        self.client = client
        self.tab_open_mode = tab_open_mode
        self._server: Any = None
        self._ws_url: str | None = None
        self._connections: set[Any] = set()
        self._handler_tasks: set[asyncio.Task[Any]] = set()
        self._sessions: dict[str, _SessionBinding] = {}
        self._browser_sessions: set[str] = set()
        self._tabs_by_id: dict[int, dict[str, Any]] = {}
        self._tabs_by_target: dict[str, dict[str, Any]] = {}
        self._browser_info: dict[str, Any] | None = None
        self._used_authorized_once = False
        self._ws_send_lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._server is not None and bool(self._ws_url)

    @property
    def ws_url(self) -> str:
        if not self._ws_url:
            raise RuntimeError("VirtualCDPServer 尚未启动。")
        return self._ws_url

    async def start(self) -> str:
        if self._server is not None and self._ws_url:
            return self._ws_url
        try:
            self._browser_info = await self.client.rpc("get_browser_info", {}, timeout=8.0)
        except Exception:
            self._browser_info = {
                "protocolVersion": "1.3",
                "product": self.client.product or "Chrome/136.0.0.0",
                "userAgent": self.client.user_agent or "Mozilla/5.0 Chrome/136.0.0.0",
                "browserName": self.client.browser_name or "chrome",
            }
        self.client.register_cdp_server(self)
        self._server = await websockets.serve(
            self._handle_playwright_ws,
            "127.0.0.1",
            0,
            max_size=64 * 1024 * 1024,
        )
        port = self._server.sockets[0].getsockname()[1]
        self._ws_url = f"ws://127.0.0.1:{port}/devtools/browser/geefox"
        return self._ws_url

    async def close(self, *, close_owned_tabs: bool = True) -> None:
        self.client.unregister_cdp_server(self)
        for task in list(self._handler_tasks):
            task.cancel()
        if self._handler_tasks:
            await asyncio.gather(*self._handler_tasks, return_exceptions=True)
        self._handler_tasks.clear()

        tab_ids = list(self._tabs_by_id.keys())
        self._sessions.clear()
        self._browser_sessions.clear()
        self._tabs_by_id.clear()
        self._tabs_by_target.clear()
        if close_owned_tabs and self.client.is_connected:
            for tid in tab_ids:
                with suppress(Exception):
                    await self.client.rpc("close_tab", {"tabId": tid}, timeout=5.0)

        for conn in list(self._connections):
            with suppress(Exception):
                await conn.close()
        self._connections.clear()
        if self._server is not None:
            self._server.close()
            with suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        self._ws_url = None

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        async with self._ws_send_lock:
            for conn in list(self._connections):
                with suppress(Exception):
                    await conn.send(raw)

    async def _emit_event(
        self,
        method: str,
        params: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> None:
        msg: dict[str, Any] = {"method": method, "params": params}
        if session_id:
            msg["sessionId"] = session_id
        await self._send_raw(msg)

    async def on_extension_cdp_event(
        self,
        tab_id: int,
        child_session_id: str | None,
        method: str,
        params: dict[str, Any],
    ) -> None:
        if tab_id not in self._tabs_by_id:
            return
        if method == "Target.attachedToTarget" and isinstance(params, dict):
            raw_target = params.get("targetInfo") or {}
            real_child_sid = str(params.get("sessionId") or "")
            if real_child_sid:
                child_target_id = str(raw_target.get("targetId") or f"sub_{real_child_sid}")
                virtual_child_sid = f"gf_sub_{uuid4().hex[:12]}"
                self._sessions[virtual_child_sid] = _SessionBinding(
                    tab_id=tab_id,
                    target_id=child_target_id,
                    child_session_id=real_child_sid,
                    is_primary=False,
                )
                target_info = {
                    **raw_target,
                    "targetId": child_target_id,
                    "browserContextId": raw_target.get("browserContextId") or "DEFAULT_CONTEXT",
                }
                parent_sids = [
                    sid
                    for sid, binding in self._sessions.items()
                    if binding.tab_id == tab_id and binding.child_session_id == child_session_id
                ]
                for psid in parent_sids:
                    await self._emit_event(
                        "Target.attachedToTarget",
                        {
                            **params,
                            "sessionId": virtual_child_sid,
                            "targetInfo": target_info,
                        },
                        session_id=psid,
                    )
                return

        if method == "Target.detachedFromTarget" and isinstance(params, dict):
            real_child_sid = str(params.get("sessionId") or "")
            if real_child_sid:
                doomed = [
                    (sid, b)
                    for sid, b in list(self._sessions.items())
                    if b.tab_id == tab_id and b.child_session_id == real_child_sid
                ]
                for vsid, _ in doomed:
                    self._sessions.pop(vsid, None)
                    parent_sids = [
                        psid
                        for psid, b in self._sessions.items()
                        if b.tab_id == tab_id and b.child_session_id == child_session_id
                    ]
                    for psid in parent_sids:
                        await self._emit_event(
                            "Target.detachedFromTarget",
                            {"sessionId": vsid, "targetId": params.get("targetId", "")},
                            session_id=psid,
                        )
                return

        target_sids = [
            sid
            for sid, binding in self._sessions.items()
            if binding.tab_id == tab_id and binding.child_session_id == child_session_id
        ]
        for sid in target_sids:
            await self._emit_event(method, params, session_id=sid)

    async def on_popup_attached(self, payload: dict[str, Any]) -> None:
        opener_tab_id = payload.get("openerTabId")
        if opener_tab_id not in self._tabs_by_id:
            return
        tab_id = int(payload["tabId"])
        target_id = str(payload.get("targetId") or f"geefox_tab_{tab_id}")
        if tab_id in self._tabs_by_id:
            return
        url = str(payload.get("url") or "about:blank")
        title = str(payload.get("title") or "")
        info = {
            "tabId": tab_id,
            "targetId": target_id,
            "url": url,
            "title": title,
            "ownedByGeeFox": True,
        }
        self._tabs_by_id[tab_id] = info
        self._tabs_by_target[target_id] = info
        sid = f"gf_sess_{uuid4().hex[:12]}"
        self._sessions[sid] = _SessionBinding(
            tab_id=tab_id,
            target_id=target_id,
            child_session_id=None,
            is_primary=True,
        )
        opener_target = self._tabs_by_id[opener_tab_id]["targetId"]
        await self._emit_event(
            "Target.attachedToTarget",
            {
                "sessionId": sid,
                "targetInfo": {
                    "targetId": target_id,
                    "type": "page",
                    "title": title,
                    "url": url,
                    "attached": True,
                    "canAccessOpener": True,
                    "openerId": opener_target,
                    "browserContextId": "DEFAULT_CONTEXT",
                },
                "waitingForDebugger": False,
            },
        )

    async def on_tab_detached(self, tab_id: int) -> None:
        info = self._tabs_by_id.pop(tab_id, None)
        if not info:
            return
        target_id = info["targetId"]
        self._tabs_by_target.pop(target_id, None)
        sids = [sid for sid, b in list(self._sessions.items()) if b.tab_id == tab_id]
        for sid in sids:
            self._sessions.pop(sid, None)
            await self._emit_event(
                "Target.detachedFromTarget",
                {"sessionId": sid, "targetId": target_id},
            )

    def _target_info_dict(self, info: dict[str, Any]) -> dict[str, Any]:
        return {
            "targetId": info["targetId"],
            "type": "page",
            "title": str(info.get("title") or ""),
            "url": str(info.get("url") or "about:blank"),
            "attached": True,
            "canAccessOpener": False,
            "browserContextId": "DEFAULT_CONTEXT",
        }

    async def _handle_playwright_ws(self, ws: Any) -> None:
        self._connections.add(ws)
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                task = asyncio.create_task(self._dispatch_cdp_message(ws, msg))
                self._handler_tasks.add(task)
                task.add_done_callback(self._handler_tasks.discard)
        except websockets.ConnectionClosed:
            pass
        finally:
            self._connections.discard(ws)

    async def _send_reply(
        self,
        ws: Any,
        mid: Any,
        *,
        session_id: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        if mid is None:
            return
        payload: dict[str, Any] = {"id": mid}
        if session_id:
            payload["sessionId"] = session_id
        if error is not None:
            payload["error"] = {"code": -32000, "message": error}
        else:
            payload["result"] = result if result is not None else {}
        async with self._ws_send_lock:
            with suppress(Exception):
                await ws.send(json.dumps(payload, ensure_ascii=False))

    async def _handle_browser_domain(
        self,
        method: str,
        params: dict[str, Any],
        *,
        fallback_tab_id: int | None = None,
    ) -> dict[str, Any]:
        if method == "Browser.getVersion":
            info = self._browser_info or {}
            return {
                "protocolVersion": str(info.get("protocolVersion") or "1.3"),
                "product": str(info.get("product") or self.client.product or "Chrome/136.0.0.0"),
                "revision": "@geefox-extension",
                "userAgent": str(info.get("userAgent") or self.client.user_agent or "Mozilla/5.0 Chrome/136.0.0.0"),
                "jsVersion": "",
            }
        if method in ("Browser.setDownloadBehavior", "Browser.resetPermissions"):
            return {}
        if method == "Browser.getWindowForTarget":
            target_id = str(params.get("targetId") or "")
            tab_id = self._tabs_by_target[target_id]["tabId"] if target_id in self._tabs_by_target else fallback_tab_id
            if tab_id is None and self._tabs_by_id:
                tab_id = next(iter(self._tabs_by_id))
            if tab_id is None:
                return {"windowId": 1, "bounds": {"left": 0, "top": 0, "width": 1280, "height": 800, "windowState": "normal"}}
            return await self.client.rpc("get_window_for_tab", {"tabId": tab_id}, timeout=6.0)
        if method == "Browser.getWindowBounds":
            tab_id = fallback_tab_id or (next(iter(self._tabs_by_id)) if self._tabs_by_id else None)
            if tab_id is None:
                return {"bounds": {"left": 0, "top": 0, "width": 1280, "height": 800, "windowState": "normal"}}
            res = await self.client.rpc("get_window_for_tab", {"tabId": tab_id}, timeout=6.0)
            return {"bounds": res.get("bounds") or {"left": 0, "top": 0, "width": 1280, "height": 800, "windowState": "normal"}}
        if method == "Browser.setWindowBounds":
            await self.client.rpc("set_window_bounds", params, timeout=6.0)
            return {}
        return {}

    async def _dispatch_cdp_message(self, ws: Any, msg: dict[str, Any]) -> None:
        mid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = msg.get("sessionId")
        reply_sid: str | None = None

        try:
            if sid:
                if str(sid) in self._browser_sessions:
                    reply_sid = str(sid)
                else:
                    binding = self._sessions.get(str(sid))
                    if binding is None:
                        await self._send_reply(ws, mid, session_id=str(sid), error=f"Session {sid} not found")
                        return
                    if method.startswith("Browser."):
                        res = await self._handle_browser_domain(method, params, fallback_tab_id=binding.tab_id)
                        await self._send_reply(ws, mid, session_id=str(sid), result=res)
                        return
                    if method == "Target.getTargetInfo":
                        target_id = str(params.get("targetId") or binding.target_id)
                        info = self._tabs_by_target.get(target_id)
                        t_info = self._target_info_dict(info) if info else {
                            "targetId": target_id,
                            "type": "page",
                            "title": "",
                            "url": "about:blank",
                            "attached": True,
                            "canAccessOpener": False,
                            "browserContextId": "DEFAULT_CONTEXT",
                        }
                        await self._send_reply(ws, mid, session_id=str(sid), result={"targetInfo": t_info})
                        return

                    res = await self.client.rpc(
                        "cdp_send",
                        {
                            "tabId": binding.tab_id,
                            "childSessionId": binding.child_session_id,
                            "method": method,
                            "params": params,
                        },
                        timeout=35.0,
                    )
                    await self._send_reply(ws, mid, session_id=str(sid), result=res if isinstance(res, dict) else {})
                    return

            # Root or browser-target CDP commands
            if method.startswith("Browser."):
                res = await self._handle_browser_domain(method, params)
                await self._send_reply(ws, mid, session_id=reply_sid, result=res)
                return

            if method in ("Target.setAutoAttach", "Target.setDiscoverTargets"):
                await self._send_reply(ws, mid, session_id=reply_sid, result={})
                return

            if method == "Target.getBrowserContexts":
                await self._send_reply(ws, mid, session_id=reply_sid, result={"browserContextIds": []})
                return

            if method == "Target.getTargetInfo":
                target_id = params.get("targetId")
                if target_id and str(target_id) in self._tabs_by_target:
                    t_info = self._target_info_dict(self._tabs_by_target[str(target_id)])
                else:
                    t_info = {
                        "targetId": "geefox_browser",
                        "type": "browser",
                        "title": "",
                        "url": "",
                        "attached": True,
                        "canAccessOpener": False,
                    }
                await self._send_reply(ws, mid, session_id=reply_sid, result={"targetInfo": t_info})
                return

            if method == "Target.getTargets":
                await self._send_reply(
                    ws,
                    mid,
                    session_id=reply_sid,
                    result={"targetInfos": [self._target_info_dict(i) for i in self._tabs_by_id.values()]},
                )
                return

            if method == "Target.attachToBrowserTarget":
                browser_sid = f"gf_browser_{uuid4().hex[:12]}"
                self._browser_sessions.add(browser_sid)
                await self._send_reply(ws, mid, session_id=reply_sid, result={"sessionId": browser_sid})
                return

            if method == "Target.createTarget":
                reuse_auth = self.tab_open_mode == "authorized_first" and not self._used_authorized_once
                self._used_authorized_once = True
                active = self.tab_open_mode == "foreground"
                created = await self.client.rpc(
                    "create_tab",
                    {
                        "url": str(params.get("url") or "about:blank"),
                        "active": active,
                        "reuseAuthorized": reuse_auth,
                    },
                    timeout=25.0,
                )
                tab_id = int(created["tabId"])
                target_id = str(created.get("targetId") or f"geefox_tab_{tab_id}")
                info = {
                    "tabId": tab_id,
                    "targetId": target_id,
                    "url": str(created.get("url") or "about:blank"),
                    "title": str(created.get("title") or ""),
                    "ownedByGeeFox": bool(created.get("ownedByGeeFox", True)),
                }
                self._tabs_by_id[tab_id] = info
                self._tabs_by_target[target_id] = info
                new_sid = f"gf_sess_{uuid4().hex[:12]}"
                self._sessions[new_sid] = _SessionBinding(
                    tab_id=tab_id,
                    target_id=target_id,
                    child_session_id=None,
                    is_primary=True,
                )
                await self._emit_event(
                    "Target.attachedToTarget",
                    {
                        "sessionId": new_sid,
                        "targetInfo": self._target_info_dict(info),
                        "waitingForDebugger": False,
                    },
                )
                await self._send_reply(ws, mid, session_id=reply_sid, result={"targetId": target_id})
                return

            if method == "Target.attachToTarget":
                target_id = str(params.get("targetId") or "")
                info = self._tabs_by_target.get(target_id)
                if info is None:
                    await self._send_reply(ws, mid, session_id=reply_sid, error=f"Target '{target_id}' not found")
                    return
                new_sid = f"gf_cdp_{uuid4().hex[:12]}"
                self._sessions[new_sid] = _SessionBinding(
                    tab_id=info["tabId"],
                    target_id=target_id,
                    child_session_id=None,
                    is_primary=False,
                )
                await self._send_reply(ws, mid, session_id=reply_sid, result={"sessionId": new_sid})
                return

            if method == "Target.detachFromTarget":
                target_sid = str(params.get("sessionId") or "")
                self._sessions.pop(target_sid, None)
                self._browser_sessions.discard(target_sid)
                await self._send_reply(ws, mid, session_id=reply_sid, result={})
                return

            if method == "Target.closeTarget":
                target_id = str(params.get("targetId") or "")
                info = self._tabs_by_target.pop(target_id, None)
                if info is not None:
                    tab_id = info["tabId"]
                    self._tabs_by_id.pop(tab_id, None)
                    sids = [k for k, b in list(self._sessions.items()) if b.tab_id == tab_id]
                    for k in sids:
                        self._sessions.pop(k, None)
                        await self._emit_event(
                            "Target.detachedFromTarget",
                            {"sessionId": k, "targetId": target_id},
                        )
                    await self.client.rpc("close_tab", {"tabId": tab_id}, timeout=8.0)
                await self._send_reply(ws, mid, session_id=reply_sid, result={"success": True})
                return

            if method in ("Storage.getCookies", "Network.getAllCookies"):
                res = await self.client.rpc("get_cookies", params, timeout=10.0)
                await self._send_reply(ws, mid, session_id=reply_sid, result=res if isinstance(res, dict) else {"cookies": []})
                return

            if method == "Storage.setCookies":
                await self.client.rpc("set_cookies", params, timeout=10.0)
                await self._send_reply(ws, mid, session_id=reply_sid, result={})
                return

            if method == "Storage.clearCookies":
                await self.client.rpc("clear_cookies", params, timeout=10.0)
                await self._send_reply(ws, mid, session_id=reply_sid, result={})
                return

            await self._send_reply(ws, mid, session_id=reply_sid, result={})
        except Exception as exc:
            err_msg = str(exc).strip() or type(exc).__name__
            await self._send_reply(ws, mid, session_id=str(sid) if sid else None, error=err_msg)


class ExtensionClient:
    """Represents one connected GeeFox browser extension WebSocket session."""

    def __init__(self, client_id: str, websocket: WebSocket) -> None:
        self.client_id = client_id
        self.websocket = websocket
        self.is_connected = True
        self.browser_name = "chrome"
        self.product = "Chrome/136.0.0.0"
        self.user_agent = ""
        self.instance_id = ""
        self.extension_version = "1.0.0"
        self.runtime_id = "rt_extension_bridge"
        self.authorized_tab_id: int | None = None
        self.managed_tab_count = 0
        self.connected_at = time.time()
        self.hello_event = asyncio.Event()
        self._pending_rpcs: dict[str, asyncio.Future[Any]] = {}
        self._cdp_servers: set[VirtualCDPServer] = set()
        self._send_lock = asyncio.Lock()

    def register_cdp_server(self, server: VirtualCDPServer) -> None:
        self._cdp_servers.add(server)

    def unregister_cdp_server(self, server: VirtualCDPServer) -> None:
        self._cdp_servers.discard(server)

    async def rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 25.0) -> Any:
        if not self.is_connected:
            raise RuntimeError("「Product Hub」扩展已断开连接，请检查浏览器窗口后重试。")
        rpc_id = f"rpc_{uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending_rpcs[rpc_id] = fut
        try:
            payload = json.dumps(
                {"type": "rpc_request", "id": rpc_id, "method": method, "params": params or {}},
                ensure_ascii=False,
            )
            async with self._send_lock:
                await self.websocket.send_text(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError(
                f"扩展执行指令 `{method}` 超时（{timeout:.0f}s），请检查浏览器状态或刷新扩展后重试。"
            ) from exc
        finally:
            self._pending_rpcs.pop(rpc_id, None)

    async def handle_incoming_message(self, msg: dict[str, Any], on_wake_token: Any) -> None:
        mtype = msg.get("type")
        if mtype == "ping":
            async with self._send_lock:
                with suppress(Exception):
                    await self.websocket.send_text(json.dumps({"type": "pong", "ts": msg.get("ts")}))
            return
        if mtype == "hello":
            self.browser_name = str(msg.get("browserName") or "chrome")
            self.product = str(msg.get("product") or "Chrome/136.0.0.0")
            self.user_agent = str(msg.get("userAgent") or "")
            self.instance_id = str(msg.get("instanceId") or "").strip()
            self.extension_version = str(msg.get("extensionVersion") or "1.0.0")
            self.runtime_id = str(msg.get("runtimeId") or "rt_extension_bridge")
            self.authorized_tab_id = msg.get("authorizedTabId")
            self.managed_tab_count = int(msg.get("managedTabCount") or 0)
            wake_token = str(msg.get("wakeToken") or "").strip()
            if wake_token:
                on_wake_token(wake_token)
            self.hello_event.set()
            return
        if mtype == "rpc_response":
            rpc_id = str(msg.get("id") or "")
            fut = self._pending_rpcs.get(rpc_id)
            if fut and not fut.done():
                if msg.get("error"):
                    fut.set_exception(RuntimeError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result"))
            return
        if mtype == "cdp_event":
            tab_id = int(msg.get("tabId") or 0)
            child_sid = msg.get("childSessionId")
            method = str(msg.get("method") or "")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            for srv in list(self._cdp_servers):
                await srv.on_extension_cdp_event(tab_id, str(child_sid) if child_sid else None, method, params)
            return
        if mtype == "popup_attached":
            for srv in list(self._cdp_servers):
                await srv.on_popup_attached(msg)
            return
        if mtype == "tab_detached":
            tab_id = int(msg.get("tabId") or 0)
            for srv in list(self._cdp_servers):
                await srv.on_tab_detached(tab_id)
            return
        if mtype == "authorized_tab_changed":
            self.authorized_tab_id = msg.get("authorizedTabId")
            return
        if mtype == "user_stopped_control":
            for srv in list(self._cdp_servers):
                await srv.close(close_owned_tabs=False)
            return

    async def fail_all_pending(self, reason: str) -> None:
        self.is_connected = False
        for fut in self._pending_rpcs.values():
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self._pending_rpcs.clear()
        for srv in list(self._cdp_servers):
            with suppress(Exception):
                await srv.close(close_owned_tabs=False)


class ExtensionBrowserProvider(BrowserProvider):
    """BrowserProvider executing directly in the user's Chrome/Edge via GeeFox Extension."""

    kind: str = "extension-bridge"
    mode: str = "connect"
    headless: bool = False
    preserves_user_viewport: bool = True
    page_scoped_routing_only: bool = True
    supports_proxy_override: bool = False
    supports_cloak_fingerprint: bool = False

    def __init__(
        self,
        hub: ExtensionBridgeHub | None = None,
        *,
        extension_config: dict[str, Any] | None = None,
        executable_path: str | None = None,
    ) -> None:
        self.hub = hub
        cfg = normalize_extension_config(extension_config)
        self.target_browser = cfg["targetBrowser"]
        self.profile_directory = cfg["profileDirectory"]
        self.tab_open_mode = cfg["tabOpenMode"]
        self.executable_path = executable_path
        self._client: ExtensionClient | None = None
        self._cdp_server: VirtualCDPServer | None = None
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    def can_reuse_for(self, other: BrowserProvider) -> bool:
        if not isinstance(other, ExtensionBrowserProvider):
            return False
        if (
            self.target_browser != other.target_browser
            or self.profile_directory != other.profile_directory
            or self.tab_open_mode != other.tab_open_mode
        ):
            return False
        return (
            self._browser is not None
            and self._browser.is_connected()
            and self._client is not None
            and self._client.is_connected
        )

    def validate(self) -> None:
        if self.executable_path:
            resolve_user_browser_executable(self.target_browser, self.executable_path)

    async def start(self) -> Browser:
        if self._browser is not None and self._browser.is_connected() and self._client and self._client.is_connected:
            return self._browser
        if self.hub is None:
            raise RuntimeError("「Product Hub」扩展桥接服务未就绪，请通过 Product Hub 服务启动。")
        self._client = await self.hub.ensure_connected(
            target_browser=self.target_browser,
            profile_directory=self.profile_directory,
            executable_path=self.executable_path,
        )
        self._cdp_server = VirtualCDPServer(self._client, tab_open_mode=self.tab_open_mode)
        ws_url = await self._cdp_server.start()
        if not self._client.is_connected or not self._cdp_server.is_running:
            await self.close()
            raise RuntimeError("「Product Hub」扩展连接已断开（浏览器可能已关闭），请确认浏览器窗口保持开启后重试。")
        self._pw = await async_playwright().start()
        try:
            try:
                self._browser = await self._pw.chromium.connect_over_cdp(ws_url, timeout=15000)
            except Exception as exc:
                if not self._client or not self._client.is_connected or not self._cdp_server or not self._cdp_server.is_running:
                    raise RuntimeError(
                        "「Product Hub」扩展连接已断开（浏览器可能已关闭），请确认浏览器窗口保持开启后重试。"
                    ) from exc
                raise
            if not self._browser.contexts:
                raise RuntimeError("通过扩展连接的浏览器未提供默认上下文。")
            return self._browser
        except BaseException:
            await self.close()
            raise

    async def new_context(self, **context_kwargs: Any) -> BrowserContext:
        for unsupported in (
            "fingerprint_config",
            "proxy_spec",
            "force_geoip_refresh",
            "custom_profile_dir",
            "profile_name",
            "proxy",
            "viewport",
        ):
            context_kwargs.pop(unsupported, None)
        if self._context is not None and self._browser and self._browser.is_connected():
            return self._context
        browser = await self.start()
        self._context = browser.contexts[0]
        return self._context

    def owns_context(self, context: BrowserContext) -> bool:
        return False

    async def close(self) -> None:
        srv, pw = self._cdp_server, self._pw
        self._cdp_server = None
        self._pw = None
        self._browser = None
        self._context = None
        self._client = None
        if srv is not None:
            with suppress(Exception):
                await srv.close(close_owned_tabs=True)
        if pw is not None:
            with suppress(Exception):
                await pw.stop()


class ExtensionBridgeHub:
    """Tracks online GeeFox browser extensions, wake tokens, and one-click pairing."""

    def __init__(self, *, store: Any, extension_dir: Path | None = None) -> None:
        self.store = store
        self.extension_dir = extension_dir or resolve_extension_dir()
        self.pair_token = store.get_or_create_extension_pair_token()
        self.listen_port: int | None = None
        self._clients: dict[str, ExtensionClient] = {}
        self._wake_tokens: dict[str, float] = {}
        self._waiters: list[asyncio.Event] = []

    def set_listen_port(self, port: int | None) -> None:
        if port and 0 < int(port) <= 65535:
            self.listen_port = int(port)

    def _prune_wake_tokens(self) -> None:
        now = time.monotonic()
        expired = [k for k, exp in self._wake_tokens.items() if exp <= now]
        for k in expired:
            self._wake_tokens.pop(k, None)

    def issue_wake_token(self) -> str:
        self._prune_wake_tokens()
        token = uuid4().hex
        self._wake_tokens[token] = time.monotonic() + 60.0
        return token

    def consume_wake_token(self, token: str) -> bool:
        self._prune_wake_tokens()
        return self._wake_tokens.pop(token, None) is not None

    def pick_client(self, target_browser: str = "auto") -> ExtensionClient | None:
        target = str(target_browser or "auto").strip().lower()
        active = [c for c in self._clients.values() if c.is_connected]
        if not active:
            return None
        active.sort(key=lambda c: c.connected_at, reverse=True)
        if target in ("chrome", "edge"):
            for client in active:
                if client.browser_name == target:
                    return client
            return None
        return active[0]

    def _notify_waiters(self) -> None:
        for ev in list(self._waiters):
            ev.set()

    def status_snapshot(self) -> dict[str, Any]:
        clients = [
            {
                "clientId": c.client_id,
                "browserName": c.browser_name,
                "product": c.product,
                "extensionVersion": c.extension_version,
                "authorizedTabId": c.authorized_tab_id,
                "managedTabCount": c.managed_tab_count,
                "connectedAt": c.connected_at,
            }
            for c in self._clients.values()
            if c.is_connected
        ]
        return {
            "connected": len(clients) > 0,
            "clients": clients,
            "listenPort": self.listen_port,
            "extensionDir": str(self.extension_dir),
            "extensionDirExists": (self.extension_dir / "manifest.json").is_file(),
            "userProfiles": {
                "chrome": discover_user_browser_profiles("chrome"),
                "edge": discover_user_browser_profiles("edge"),
            },
        }

    async def handle_websocket(self, websocket: WebSocket) -> None:
        port = websocket.url.port
        if port:
            self.set_listen_port(port)

        token = str(websocket.query_params.get("token") or "")
        if not token or not hmac.compare_digest(token, self.pair_token):
            await websocket.close(code=4401, reason="Invalid pairing token")
            return

        origin = str(websocket.headers.get("origin") or "").strip().lower()
        if origin and not origin.startswith(("chrome-extension://", "extension://", "moz-extension://")):
            await websocket.close(code=4403, reason="Forbidden extension origin")
            return

        await websocket.accept()
        client_id = f"ext_{uuid4().hex[:10]}"
        client = ExtensionClient(client_id, websocket)
        self._clients[client_id] = client

        def _on_wake(wt: str) -> None:
            self.consume_wake_token(wt)
            self._notify_waiters()

        async def _evict_duplicate_clients() -> None:
            if not client.instance_id:
                return
            duplicates = [
                (cid, old)
                for cid, old in list(self._clients.items())
                if cid != client_id and old.instance_id == client.instance_id
            ]
            for cid, old in duplicates:
                self._clients.pop(cid, None)
                await old.fail_all_pending("浏览器扩展建立了新的连接会话。")
                with suppress(Exception):
                    await old.websocket.close(code=4000, reason="Replaced by newer session")

        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    was_ready = client.hello_event.is_set()
                    await client.handle_incoming_message(msg, _on_wake)
                    if msg.get("type") == "hello":
                        await _evict_duplicate_clients()
                    if not was_ready and client.hello_event.is_set():
                        self._notify_waiters()
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("Extension WS loop ended: %s", exc)
        finally:
            self._clients.pop(client_id, None)
            await client.fail_all_pending("浏览器扩展连接已断开。")

    def render_wake_html(
        self,
        *,
        wake_token: str,
        port: int,
        runtime_id: str,
        lang: str = "zh-CN",
    ) -> str:
        payload = json.dumps(
            {
                "port": port,
                "pairToken": self.pair_token,
                "wakeToken": wake_token,
                "runtimeId": runtime_id,
            },
            ensure_ascii=False,
        )
        escaped_payload = html.escape(payload, quote=True)
        ext_dir_escaped = html.escape(str(self.extension_dir))
        resolved_lang = _resolve_wake_lang(lang)
        if resolved_lang == "en-US":
            return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="geefox-extension-wake" content="{escaped_payload}" />
  <title>Product Hub — Auto Pair</title>
  <style>
    :root {{ color-scheme: light dark; --bg: #f3f5fa; --surface: #fff; --line: #e3e8f0; --fg: #182235; --muted: #45536a; --accent: #2459e8; --accent-soft: #eaf0ff; --success: #22724f; --success-bg: #e3f2e8; --danger: #a73a32; --danger-bg: #faeeeb; }}
    @media (prefers-color-scheme: dark) {{ :root {{ --bg: #0f1624; --surface: #172133; --line: #28364f; --fg: #edf2fc; --muted: #a2b1c9; --accent: #5d87ff; --accent-soft: #1b2c4e; --success: #45b384; --success-bg: #163329; --danger: #e27870; --danger-bg: #3b1e21; }} }}
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; background: var(--bg); color: var(--fg); font: 14px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
    .card {{ width: min(520px, 100%); padding: 24px; border-radius: 16px; border: 1px solid var(--line); background: var(--surface); box-shadow: 0 12px 32px rgba(15, 23, 42, .08); }}
    h1 {{ margin: 0 0 6px; font-size: 18px; }}
    p {{ margin: 0 0 14px; color: var(--muted); }}
    .status {{ padding: 12px 14px; border-radius: 10px; font-weight: 600; background: var(--accent-soft); color: var(--accent); margin-bottom: 16px; }}
    .status[data-state="connected"] {{ background: var(--success-bg); color: var(--success); }}
    .status[data-state="error"] {{ background: var(--danger-bg); color: var(--danger); }}
    .guide {{ border-top: 1px solid var(--line); padding-top: 14px; font-size: 13px; color: var(--muted); }}
    .guide ol {{ margin: 8px 0 12px; padding-left: 20px; }}
    code {{ padding: 2px 6px; border-radius: 5px; background: var(--bg); font-family: Consolas, monospace; font-size: 12px; color: var(--fg); word-break: break-all; }}
    button {{ cursor: pointer; border: 0; border-radius: 8px; padding: 8px 14px; font-weight: 600; background: var(--accent); color: #fff; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Product Hub · One-Click Pair</h1>
    <p>Product Hub is connecting to your everyday browser.</p>
    <div id="geefox-wake-status" class="status" data-state="waiting">Waiting for the "Product Hub" extension to respond…</div>
    <section class="guide">
      <strong>If it does not close automatically after 3 seconds, load the extension for first-time setup:</strong>
      <ol>
        <li>Open <code>chrome://extensions</code> or <code>edge://extensions</code> and enable <strong>Developer Mode</strong> in the top-right corner.</li>
        <li>Click <strong>Load unpacked</strong> and select the folder:<br /><code>{ext_dir_escaped}</code></li>
        <li>After loading the extension, refresh this page to complete pairing automatically.</li>
      </ol>
      <button type="button" onclick="fetch('/desktop/extension/open-folder', {{method:'POST'}})">Open Extension Folder</button>
    </section>
  </main>
</body>
</html>"""
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="geefox-extension-wake" content="{escaped_payload}" />
  <title>Product Hub — 自动配对</title>
  <style>
    :root {{ color-scheme: light dark; --bg: #f3f5fa; --surface: #fff; --line: #e3e8f0; --fg: #182235; --muted: #45536a; --accent: #2459e8; --accent-soft: #eaf0ff; --success: #22724f; --success-bg: #e3f2e8; --danger: #a73a32; --danger-bg: #faeeeb; }}
    @media (prefers-color-scheme: dark) {{ :root {{ --bg: #0f1624; --surface: #172133; --line: #28364f; --fg: #edf2fc; --muted: #a2b1c9; --accent: #5d87ff; --accent-soft: #1b2c4e; --success: #45b384; --success-bg: #163329; --danger: #e27870; --danger-bg: #3b1e21; }} }}
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; background: var(--bg); color: var(--fg); font: 14px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }}
    .card {{ width: min(520px, 100%); padding: 24px; border-radius: 16px; border: 1px solid var(--line); background: var(--surface); box-shadow: 0 12px 32px rgba(15, 23, 42, .08); }}
    h1 {{ margin: 0 0 6px; font-size: 18px; }}
    p {{ margin: 0 0 14px; color: var(--muted); }}
    .status {{ padding: 12px 14px; border-radius: 10px; font-weight: 600; background: var(--accent-soft); color: var(--accent); margin-bottom: 16px; }}
    .status[data-state="connected"] {{ background: var(--success-bg); color: var(--success); }}
    .status[data-state="error"] {{ background: var(--danger-bg); color: var(--danger); }}
    .guide {{ border-top: 1px solid var(--line); padding-top: 14px; font-size: 13px; color: var(--muted); }}
    .guide ol {{ margin: 8px 0 12px; padding-left: 20px; }}
    code {{ padding: 2px 6px; border-radius: 5px; background: var(--bg); font-family: Consolas, monospace; font-size: 12px; color: var(--fg); word-break: break-all; }}
    button {{ cursor: pointer; border: 0; border-radius: 8px; padding: 8px 14px; font-weight: 600; background: var(--accent); color: #fff; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Product Hub · 一键配对</h1>
    <p>Product Hub 正在连接您当前的日常浏览器环境。</p>
    <div id="geefox-wake-status" class="status" data-state="waiting">正在等待「Product Hub」扩展自动响应…</div>
    <section class="guide">
      <strong>如果超过 3 秒仍未自动关闭，请按以下步骤首次加载扩展：</strong>
      <ol>
        <li>在地址栏打开 <code>chrome://extensions</code> 或 <code>edge://extensions</code>，开启右上角<strong>开发者模式</strong>。</li>
        <li>点击<strong>加载已解压的扩展程序</strong>，选择目录：<br /><code>{ext_dir_escaped}</code></li>
        <li>安装完成后刷新本页，即可全自动完成配对并关闭此标签页。</li>
      </ol>
      <button type="button" onclick="fetch('/desktop/extension/open-folder', {{method:'POST'}})">在资源管理器中打开扩展目录</button>
    </section>
  </main>
</body>
</html>"""

    async def trigger_one_click_pair(
        self,
        *,
        target_browser: str = "auto",
        profile_directory: str = "",
        executable_path: str | None = None,
        runtime_id: str = "rt_extension_bridge",
        port_override: int | None = None,
        lang: str | None = None,
    ) -> dict[str, Any]:
        port = port_override or self.listen_port
        if not port:
            raise RuntimeError("桌面后端监听端口尚未就绪，请稍后再试。")
        wake_token = self.issue_wake_token()
        wake_url = f"http://127.0.0.1:{port}/desktop/extension/wake?token={quote(wake_token)}&runtimeId={quote(runtime_id)}"
        if str(lang or "").strip():
            wake_url += f"&lang={quote(_resolve_wake_lang(lang))}"
        launched = launch_user_browser_for_wake(
            target_browser,
            profile_directory,
            wake_url,
            executable_path=executable_path,
        )
        return {
            "ok": True,
            "wakeToken": wake_token,
            "wakeUrl": wake_url,
            **launched,
        }

    async def ensure_connected(
        self,
        *,
        target_browser: str = "auto",
        profile_directory: str = "",
        executable_path: str | None = None,
        timeout: float = 35.0,
    ) -> ExtensionClient:
        existing = self.pick_client(target_browser)
        if existing is not None:
            return existing

        waiter = asyncio.Event()
        self._waiters.append(waiter)
        try:
            await self.trigger_one_click_pair(
                target_browser=target_browser,
                profile_directory=profile_directory,
                executable_path=executable_path,
            )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                found = self.pick_client(target_browser)
                if found is not None and found.hello_event.is_set():
                    return found
                waiter.clear()
                found = self.pick_client(target_browser)
                if found is not None and found.hello_event.is_set():
                    return found
                remaining = max(0.05, deadline - time.monotonic())
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(waiter.wait(), timeout=min(0.5, remaining))
            raise RuntimeError(
                "已打开用户浏览器配对页，但未在超时时间内收到「Product Hub」扩展连接。"
                "请确认已在浏览器扩展管理中加载并启用 Product Hub 扩展后重试。"
            )
        finally:
            with suppress(ValueError):
                self._waiters.remove(waiter)

    async def disconnect_all(self, *, close_owned: bool = False) -> None:
        for client in list(self._clients.values()):
            if client.is_connected:
                with suppress(Exception):
                    await client.rpc("disconnect_all", {"closeOwned": close_owned}, timeout=4.0)

    async def close_all(self) -> None:
        for client in list(self._clients.values()):
            await client.fail_all_pending("Product Hub 服务已关闭。")
            with suppress(Exception):
                await client.websocket.close()
        self._clients.clear()
