"""Isolated subprocess Code Flow runner with ephemeral loopback JSON-RPC bridge."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sys
import time
from typing import Any, Awaitable, Callable
import uuid

import httpx
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from backend.code_flow_schema import (
    is_managed_browser_code_flow,
    normalize_code_flow_workflow,
    validate_code_flow_inputs,
)
from backend.code_flow_security import (
    SecretRedactor,
    collect_secret_values_from_inputs,
)
from backend.dynamic_proxy_pool import (
    DynamicProxyPoolManager,
    format_endpoint_key,
    register_proxy_secrets,
)
from backend.runtime_providers import DesktopBrowserPool, create_provider_from_profile
from backend.store import DesktopStore
from geefox_actuator.browser.provider import NoBrowserProvider
from geefox_actuator.browser.proxy import LocalProxyBridge, ProxyResolverContext, ProxySpec, parse_proxy_url
from geefox_actuator.browser.session import (
    BrowserSession,
    _UNSET as _SESSION_UNSET,
    sanitize_http_headers,
)
from geefox_actuator.engine.nodes.ai_doc_nodes import _strip_json_fences, exec_doc_ocr
from geefox_actuator.engine.nodes.cache_nodes import _build_cache_key, _open_cache_backend
from geefox_actuator.engine.nodes.storage_system_nodes import exec_io_database, exec_io_file
from geefox_actuator.engine.scope import ExecutionScope, StateStore
from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.models.ir import GFlowNode
from geefox_actuator.server.sessions import SessionActivity, SessionHub

log = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKER_SCRIPT = Path(__file__).resolve().parent / "code_flow_worker.py"
_MAX_STAGE_LOGS = 500
_MAX_RUN_LOGS = 2000
_MAX_DATASET_SNAPSHOT_ROWS = 5000
_STREAM_LINE_CAP_BYTES = 16 * 1024
_RPC_MAX_BODY_BYTES = 16 * 1024 * 1024
_RPC_HEADER_TIMEOUT_SEC = 15.0
_RPC_BODY_TIMEOUT_SEC = 30.0

_HIGH_RISK_COOKIE_NAME_RE = re.compile(
    r"(?i)(session|sess|sid|token|auth|jwt|csrf|xsrf|clearance|secret|apikey|api_key|pass|ticket|credential|login|oauth|bearer|sso|remember|passport)"
)

_QUERY_ALL_JS = """([sel, fields, limit]) => {
  const nodes = Array.from(document.querySelectorAll(sel)).slice(0, limit);
  const extract = (root, spec) => {
    const raw = String(spec || '').trim();
    if (!raw || raw === 'text') return (root.innerText || root.textContent || '').trim();
    if (raw === 'html') return root.innerHTML;
    if (raw.startsWith('@')) return root.getAttribute(raw.slice(1));
    const sep = raw.indexOf('::');
    if (sep !== -1) {
      const subSel = raw.slice(0, sep).trim();
      const target = subSel ? root.querySelector(subSel) : root;
      if (!target) return null;
      const what = raw.slice(sep + 2).trim();
      if (!what || what === 'text') return (target.innerText || target.textContent || '').trim();
      if (what === 'html') return target.innerHTML;
      if (what.startsWith('@')) return target.getAttribute(what.slice(1));
      return (target.innerText || target.textContent || '').trim();
    }
    const sub = root.querySelector(raw);
    return sub ? (sub.innerText || sub.textContent || '').trim() : null;
  };
  return nodes.map((el) => {
    if (!fields || Object.keys(fields).length === 0) {
      return {
        text: (el.innerText || el.textContent || '').trim(),
        html: el.innerHTML,
        href: el.getAttribute('href'),
        src: el.getAttribute('src'),
      };
    }
    const row = {};
    for (const [k, spec] of Object.entries(fields)) {
      row[k] = extract(el, spec);
    }
    return row;
  });
}"""


def is_high_risk_cookie(cookie: dict[str, Any]) -> bool:
    """Return True only for auth/session/token/httpOnly or long opaque cookies (never trivial UI prefs)."""
    val = str(cookie.get("value") or "")
    stripped = val.strip()
    if len(stripped) < 6:
        return False
    if bool(cookie.get("httpOnly")):
        return True
    name = str(cookie.get("name") or "").strip()
    if name and _HIGH_RISK_COOKIE_NAME_RE.search(name):
        return True
    if len(stripped) >= 20 and " " not in stripped:
        return True
    return False


def _register_cdp_url_in_redactor(redactor: SecretRedactor, ws_url: str | None) -> None:
    if not ws_url:
        return
    redactor.register(ws_url)
    marker = "/devtools/browser/"
    if marker in ws_url:
        token = ws_url.split(marker, 1)[1].split("?", 1)[0].strip()
        if token:
            redactor.register(token)


async def _wait_for_leader_exit(
    proc: asyncio.subprocess.Process,
    *,
    timeout: float | None = None,
) -> int:
    """Wait until the subprocess leader exits without blocking on grandchildren holding pipes open.

    In CPython asyncio, `proc.wait()` waits for both leader exit AND EOF on all stdout/stderr pipes.
    When a worker spawns a daemonized grandchild that inherits stdout/stderr, `proc.returncode` becomes
    non-None immediately upon leader exit even though `proc.wait()` would hang until pipe EOF.
    """
    if proc.returncode is not None:
        return proc.returncode

    wait_task = asyncio.create_task(proc.wait())

    async def _watch_returncode() -> int:
        while proc.returncode is None:
            await asyncio.sleep(0.025)
        return proc.returncode

    watch_task = asyncio.create_task(_watch_returncode())
    try:
        done, pending = await asyncio.wait(
            {wait_task, watch_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if pending:
            with suppress(Exception):
                await asyncio.gather(*pending, return_exceptions=True)
        if not done:
            raise asyncio.TimeoutError()
        if proc.returncode is not None:
            return proc.returncode
        return int(done.pop().result())
    except BaseException:
        for t in (wait_task, watch_task):
            if not t.done():
                t.cancel()
        with suppress(Exception):
            await asyncio.gather(wait_task, watch_task, return_exceptions=True)
        raise


async def terminate_process_group(
    proc: asyncio.subprocess.Process | None,
    *,
    pgid: int | None = None,
    grace_sec: float = 1.0,
) -> None:
    """Terminate a child subprocess and its entire process group (SIGTERM -> grace -> unconditional SIGKILL)."""
    effective_pgid = pgid if pgid is not None else (proc.pid if (proc is not None and sys.platform != "win32" and proc.pid) else None)
    if proc is not None and proc.returncode is None:
        try:
            if sys.platform != "win32" and effective_pgid:
                os.killpg(effective_pgid, signal.SIGTERM)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            pass
        except Exception:
            with suppress(Exception):
                proc.terminate()

        with suppress(asyncio.TimeoutError, Exception):
            await _wait_for_leader_exit(proc, timeout=max(0.1, grace_sec))

    # Always SIGKILL the recorded process group even if the leader already exited so
    # daemonized grandchildren cannot survive or hold stdout/stderr pipes open.
    if sys.platform != "win32" and effective_pgid:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(effective_pgid, signal.SIGKILL)
    if proc is not None:
        if proc.returncode is None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                proc.kill()
        with suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=2.0)


@dataclass
class CodeFlowRunResult:
    runId: str
    ruleId: str
    status: str  # "completed" | "failed" | "stopped"
    durationMs: float
    error: str | None = None
    traceback: str | None = None
    result: Any = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    datasets: dict[str, list[Any]] = field(default_factory=dict)
    datasetCounts: dict[str, int] = field(default_factory=dict)
    totalRows: int = 0
    logs: list[dict[str, Any]] = field(default_factory=list)
    dryRun: bool = False
    httpStats: dict[str, int] = field(default_factory=dict)
    sessionId: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.status == "completed",
            "runId": self.runId,
            "ruleId": self.ruleId,
            "flowKind": "code",
            "status": self.status,
            "durationMs": round(self.durationMs, 1),
            "error": self.error,
            "result": self.result,
            "stages": self.stages,
            "traces": self.stages,
            "datasets": self.datasets,
            "datasetCounts": self.datasetCounts,
            "totalRows": self.totalRows,
            "logs": self.logs,
            "dryRun": self.dryRun,
            "httpStats": self.httpStats,
        }
        if self.sessionId:
            out["sessionId"] = self.sessionId
        return out


class _NoOpReadonlyCache:
    """Dry-run fallback when local SQLite cache DB does not yet exist on disk."""

    async def get(self, key: str, *, sliding_ttl: int | None = None) -> tuple[bool, Any, float]:
        return False, None, -2.0

    async def exists_many(self, keys: list[str]) -> list[bool]:
        return [False for _ in keys]

    async def close(self) -> None:
        return None


class _DryRunSentinel:
    pass


_DELETED_SENTINEL = _DryRunSentinel()


class CodeFlowRunner:
    """Executes a Code Flow inside an isolated Python subprocess with loopback JSON-RPC."""

    def __init__(
        self,
        *,
        store: DesktopStore,
        node_manager: Any = None,
        pi_service: Any = None,
        broadcaster: Any = None,
        proxy_context: ProxyResolverContext | None = None,
        dynamic_proxy_pool: DynamicProxyPoolManager | None = None,
        hub: SessionHub | None = None,
        browsers: DesktopBrowserPool | None = None,
        extension_hub: Any = None,
        on_progress: Callable[[list[dict[str, Any]], dict[str, list[Any]], str], Awaitable[None] | None] | None = None,
        on_human_checkpoint: Callable[[dict[str, Any] | None], Awaitable[None] | None] | None = None,
        emit_hook_after_persist: Callable[[str, list[Any], dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        self.store = store
        self.node_manager = node_manager
        self.pi_service = pi_service
        self.broadcaster = broadcaster
        self.proxy_context = proxy_context
        self.dynamic_proxy_pool = dynamic_proxy_pool
        self.hub = hub
        self.browsers = browsers
        self.extension_hub = extension_hub
        self.on_progress = on_progress
        self.on_human_checkpoint = on_human_checkpoint
        self.emit_hook_after_persist = emit_hook_after_persist

        self.live_stages: list[dict[str, Any]] = []
        self.live_datasets: dict[str, list[Any]] = {}
        self.live_dataset_counts: dict[str, int] = {}
        self.live_total_rows: int = 0
        self.live_logs: list[dict[str, Any]] = []
        self.redactor: SecretRedactor = SecretRedactor()
        self._proc: asyncio.subprocess.Process | None = None
        self._pgid: int | None = None
        self._stop_requested = False
        self._rpc_token_revoked = False
        self._kill_escalation_task: asyncio.Task[None] | None = None
        self._active_checkpoint_id: str | None = None

    def request_stop(self, *, grace_sec: float = 2.0) -> None:
        self._stop_requested = True
        self._rpc_token_revoked = True
        if self._active_checkpoint_id and self.hub is not None:
            self.hub.resolve_human_checkpoint(self._active_checkpoint_id, action="cancel")
        proc = self._proc
        pgid = self._pgid
        if proc is not None and proc.returncode is None:
            try:
                if sys.platform != "win32" and pgid:
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    proc.terminate()
            except (ProcessLookupError, PermissionError, OSError):
                pass
            except Exception:
                with suppress(Exception):
                    proc.terminate()

            # Escalate to SIGKILL after grace_sec if the worker ignores SIGTERM.
            if self._kill_escalation_task is None or self._kill_escalation_task.done():
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None and not loop.is_closed():
                    async def _escalate_kill(
                        target_proc: asyncio.subprocess.Process = proc,
                        target_pgid: int | None = pgid,
                        wait_sec: float = max(0.2, float(grace_sec)),
                    ) -> None:
                        try:
                            if target_proc.returncode is None:
                                with suppress(asyncio.TimeoutError, Exception):
                                    await asyncio.wait_for(target_proc.wait(), timeout=wait_sec)
                        finally:
                            if sys.platform != "win32" and target_pgid:
                                with suppress(ProcessLookupError, PermissionError, OSError):
                                    os.killpg(target_pgid, signal.SIGKILL)
                            elif target_proc.returncode is None:
                                with suppress(ProcessLookupError, PermissionError, OSError):
                                    target_proc.kill()

                    self._kill_escalation_task = loop.create_task(_escalate_kill())
        elif sys.platform != "win32" and pgid:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)

    def _open_cache_for_run(self, *, dry_run: bool) -> tuple[dict[str, Any], Any]:
        if self.node_manager is None:
            raise RuntimeError("节点管理器不可用，无法访问持久化缓存。")
        prof = self.node_manager.resolve_profile("builtin.cache", "")
        pvals = prof["values"]
        driver = str(pvals.get("driver") or "sqlite_local")
        if dry_run:
            if driver == "sqlite_local":
                db_name = str(pvals.get("dbName") or "cache.db").strip()
                db_path = self.node_manager.root.parent / "cache" / Path(db_name).name
                if not db_path.exists():
                    return prof, _NoOpReadonlyCache()
                _, backend = _open_cache_backend(self.node_manager, "")
                return prof, backend
            # External backends are never written during dry-run; read-only overlay only.
            return prof, _NoOpReadonlyCache()
        return _open_cache_backend(self.node_manager, "")

    async def run(
        self,
        workflow_raw: dict[str, Any],
        *,
        inputs: dict[str, Any] | None = None,
        run_id: str | None = None,
        rule_id: str | None = None,
        rule_name: str | None = None,
        dry_run: bool = False,
        mode: str | None = None,
        trigger_source: str = "manual",
        schedule_id: str | None = None,
        timeout_seconds: float | None = None,
        allow_secrets: bool = True,
        runtime: dict[str, Any] | None = None,
        headless: bool | None = None,
        browser_session_id: str | None = None,
        load_storage_snapshot: bool | None = None,
        auto_skip_human: bool | None = None,
        browser_provider_factory: Callable[..., Any] | None = None,
    ) -> CodeFlowRunResult:
        workflow = normalize_code_flow_workflow(workflow_raw, validate_syntax=True)
        resolved_inputs = validate_code_flow_inputs(workflow, inputs)

        effective_run_id = run_id or f"{'dry' if dry_run else 'run'}_{uuid.uuid4().hex[:16]}"
        effective_rule_id = str(rule_id or workflow.get("id") or effective_run_id)
        effective_rule_name = str(rule_name or workflow.get("name") or effective_rule_id)
        effective_mode = str(mode or ("dry_run" if dry_run else trigger_source or "production"))
        effective_timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else (workflow.get("timeoutSeconds") or 1800)
        )
        is_managed_browser = is_managed_browser_code_flow(workflow)
        cdp_enabled = bool(workflow.get("browserCdpEnabled", False))
        effective_auto_skip_human = (
            bool(auto_skip_human)
            if auto_skip_human is not None
            else (bool(dry_run) and not browser_session_id)
        )

        # Ensure shared modules are materialized on disk before spawning worker.
        code_modules_dir = await asyncio.to_thread(self.store.materialize_shared_modules)

        # Prepare secret redactor with any sensitive runtime input values.
        redactor = SecretRedactor(
            collect_secret_values_from_inputs(resolved_inputs, workflow.get("inputs"))
        )
        self.redactor = redactor
        self._rpc_token_revoked = False
        self._pgid = None
        self._kill_escalation_task = None
        self._active_checkpoint_id = None

        managed_session: BrowserSession | None = None
        managed_session_id: str | None = None
        managed_provider: Any = None
        ephemeral_artifact_dir: Path | None = None
        preview_started = False
        active_browser_proxy_profile: dict[str, Any] | None = None

        async def _resolve_profile_to_spec(
            prof: dict[str, Any],
            *,
            session_key: str,
            force_rotate: bool = False,
        ) -> ProxySpec:
            register_proxy_secrets(redactor, profile=prof)
            if str(prof.get("sourceType") or "static") == "dynamic_pool":
                if self.dynamic_proxy_pool is not None:
                    spec = await self.dynamic_proxy_pool.acquire(
                        prof,
                        session_key=session_key,
                        force_rotate=force_rotate,
                    )
                elif self.proxy_context is not None and self.proxy_context.acquire_dynamic is not None:
                    spec = await self.proxy_context.acquire_dynamic(
                        prof,
                        session_key=session_key,
                        force_rotate=force_rotate,
                    )
                else:
                    raise RuntimeError("当前运行环境未启用动态代理池管理器。")
            else:
                spec = ProxySpec.from_dict(prof)
            register_proxy_secrets(redactor, spec=spec)
            return spec

        if is_managed_browser:
            if not isinstance(runtime, dict) or not runtime.get("id") or runtime.get("id") == "rt_none":
                raise ValueError("托管浏览器模式需要配置有效的浏览器运行环境（不能为 rt_none）。")
            eff_runtime = {**runtime, "headless": bool(headless)} if headless is not None else dict(runtime)
            rt_kind = str(eff_runtime.get("kind") or "")
            rt_conn = str(eff_runtime.get("connectionMode") or "")
            if cdp_enabled and (rt_kind == "extension-bridge" or rt_conn == "connect"):
                raise ValueError(
                    "原生 Playwright CDP 逃生舱不支持 Product Hub 插件连接或外部 CDP 连接模式，请使用托管启动的 Chromium/CloakBrowser 运行环境。"
                )
            if dry_run and not allow_secrets and rt_kind == "extension-bridge":
                raise ValueError("未保存的内联试跑禁止使用 Product Hub 插件连接，请先保存流程或改用托管 Chromium 环境。")

            force_ephemeral = bool(dry_run)
            eff_load_snapshot = (
                bool(load_storage_snapshot)
                if load_storage_snapshot is not None
                else (bool(dry_run) and bool(allow_secrets))
            )
            if browser_provider_factory is not None:
                managed_provider = browser_provider_factory(
                    eff_runtime,
                    force_ephemeral=force_ephemeral,
                    load_storage_snapshot=eff_load_snapshot,
                    expose_cdp=cdp_enabled,
                )
            else:
                managed_provider = create_provider_from_profile(
                    eff_runtime,
                    pool=self.browsers,
                    data_dir=self.store.data_dir,
                    extension_hub=self.extension_hub,
                    force_ephemeral=force_ephemeral,
                    load_storage_snapshot=eff_load_snapshot,
                    expose_cdp=cdp_enabled,
                )
            managed_provider.validate()

            rt_proxy_raw = str(eff_runtime.get("proxyUrl") or "").strip()
            if rt_proxy_raw and "@" in rt_proxy_raw:
                with suppress(Exception):
                    parsed_rt_px = parse_proxy_url(rt_proxy_raw)
                    if parsed_rt_px.password:
                        redactor.register(parsed_rt_px.password)

            managed_session_id = browser_session_id or (
                f"dry_{effective_run_id}" if dry_run else f"task_{effective_run_id}"
            )
            if dry_run:
                ephemeral_artifact_dir = (
                    self.store.data_dir / "ephemeral-artifacts" / f"{effective_run_id}_{uuid.uuid4().hex[:8]}"
                )
                ephemeral_artifact_dir.mkdir(parents=True, exist_ok=True)
                run_artifact_dir = ephemeral_artifact_dir
            else:
                run_artifact_dir = self.hub.artifact_dir if self.hub is not None else (self.store.data_dir / "artifacts")

            managed_session = BrowserSession(
                session_id=managed_session_id,
                provider=managed_provider,
                headless=bool(eff_runtime.get("headless", True)),
                artifact_dir=run_artifact_dir,
            )
            if self.proxy_context is not None and isinstance(self.proxy_context.default_override, dict):
                ov = self.proxy_context.default_override
                if ov.get("direct") is True:
                    managed_session.explicit_direct_proxy = True
                elif str(ov.get("sourceType") or "static") == "dynamic_pool":
                    ov_spec = await _resolve_profile_to_spec(
                        ov,
                        session_key=f"browser:{effective_run_id}",
                        force_rotate=False,
                    )
                    active_browser_proxy_profile = ov
                    await managed_session.switch_proxy(
                        ov_spec,
                        apply_scope="all",
                        preserve_state=False,
                        reopen_url=False,
                    )
                elif ov.get("host") and ov.get("port"):
                    ov_spec = ProxySpec.from_dict(ov)
                    register_proxy_secrets(redactor, profile=ov, spec=ov_spec)
                    active_browser_proxy_profile = ov
                    await managed_session.switch_proxy(
                        ov_spec,
                        apply_scope="all",
                        preserve_state=False,
                        reopen_url=False,
                    )

        allowed_secrets: set[str] = (
            set()
            if not allow_secrets
            else {
                str(s).strip()
                for s in (workflow.get("requiredSecrets") or [])
                if str(s).strip()
            }
        )

        stages: list[dict[str, Any]] = []
        stages_by_id: dict[str, dict[str, Any]] = {}
        stage_start_mono: dict[str, float] = {}
        datasets: dict[str, list[Any]] = {}
        dataset_counts: dict[str, int] = {}
        run_logs: list[dict[str, Any]] = []
        active_stage_id: str | None = None

        self.live_stages = stages
        self.live_datasets = datasets
        self.live_dataset_counts = dataset_counts
        self.live_total_rows = 0
        self.live_logs = run_logs

        # Ephemeral overlays for dry_run=True (zero mutations to real DB/KV/dedupe)
        dry_kv: dict[tuple[str, str], Any] = {}
        dry_dedupe: dict[str, set[str]] = {}
        relay_bridges: dict[str, LocalProxyBridge] = {}
        bridge_url_to_endpoint: dict[str, str] = {}
        bridge_url_to_key: dict[str, str] = {}

        async def _expose_spec_for_worker(spec: ProxySpec) -> str:
            if spec.relay_url or spec.protocol == "socks4":
                key = f"{spec.protocol}|{spec.host}|{spec.port}|{spec.username}|{spec.password}|{spec.relay_url}"
                bridge = relay_bridges.get(key)
                if bridge is None or bridge.port == 0:
                    # Keep the per-run bridge pool bounded if a flow rotates through many leases
                    if len(relay_bridges) >= 64:
                        oldest_key, oldest_bridge = next(iter(relay_bridges.items()))
                        relay_bridges.pop(oldest_key, None)
                        with suppress(Exception):
                            await oldest_bridge.close()
                    bridge = LocalProxyBridge(spec)
                    await bridge.start()
                    relay_bridges[key] = bridge
                local_url = bridge.local_http_url
                bridge_url_to_endpoint[local_url] = format_endpoint_key(spec.host, spec.port)
                bridge_url_to_key[local_url] = key
                return local_url
            return spec.as_url()

        # Host-side ExecutionScope for managed node proxies (io.database / io.file / doc.ocr)
        proxy_scope = ExecutionScope(
            inputs={"$runId": effective_run_id},
            state_store=StateStore([]),
            local_bindings={"$runId": effective_run_id},
            dry_run=dry_run,
        )
        proxy_session = BrowserSession(
            session_id=f"codeflow_{effective_run_id}",
            provider=NoBrowserProvider(),
            headless=True,
            artifact_dir=str(self.store.data_dir / "artifacts"),
        )

        def _require_managed_session() -> BrowserSession:
            if not is_managed_browser or managed_session is None:
                raise RuntimeError(
                    "当前代码流运行在无浏览器模式（browserMode='none'），无法调用 ctx.browser.*。"
                    "请在流程契约中开启「托管浏览器」模式。"
                )
            return managed_session

        async def _ensure_browser_page() -> Any:
            nonlocal preview_started
            sess = _require_managed_session()
            was_started = sess.is_started
            page = await sess.ensure_started()
            if not was_started or not preview_started:
                await sess.start_preview(effective_run_id)
                preview_started = True
            if cdp_enabled and managed_provider is not None:
                _register_cdp_url_in_redactor(redactor, getattr(managed_provider, "cdp_ws_url", None))
            return page

        async def _notify_checkpoint(cp: dict[str, Any] | None) -> None:
            if self.on_human_checkpoint is not None:
                try:
                    cb_res = self.on_human_checkpoint(cp)
                    if asyncio.iscoroutine(cb_res):
                        await cb_res
                except Exception:
                    pass

        async def _handle_browser_rpc(method: str, params: dict[str, Any]) -> Any:
            nonlocal active_browser_proxy_profile, preview_started
            sess = _require_managed_session()

            # Non-locking or pre-start-safe RPCs
            if method == "browser.sleep":
                total_sec = max(0.0, min(float(params.get("ms") or 0) / 1000.0, max(1.0, effective_timeout)))
                deadline = time.monotonic() + total_sec
                while not self._stop_requested and not self._rpc_token_revoked:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    await asyncio.sleep(min(0.1, rem))
                return {"ok": True}

            if method == "browser.start_capture":
                url_pattern = str(params.get("urlPattern") or "")
                methods_in = params.get("methods")
                methods_list = [str(m).upper() for m in methods_in] if isinstance(methods_in, list) and methods_in else None
                json_only = bool(params.get("jsonOnly", True))
                capture_id = f"cap_{uuid.uuid4().hex[:10]}"
                sess.register_network_tap(capture_id, url_pattern, methods=methods_list, json_only=json_only)
                return {"captureId": capture_id}

            if method == "browser.read_captured":
                capture_id = str(params.get("captureId") or "")
                tap = sess.network_taps.get(capture_id)
                if tap is None:
                    raise KeyError(f"未找到网络监听捕获 ID：{capture_id}")
                clear = bool(params.get("clear", True))
                limit = max(1, min(1000, int(params.get("limit") or 100)))
                entries = tap.pop_entries(clear=clear, limit=limit)
                return {
                    "items": [
                        {
                            "url": e.get("url", ""),
                            "method": e.get("method", "GET"),
                            "status": e.get("status"),
                            "headers": sanitize_http_headers(e.get("headers")),
                            "body": e.get("body"),
                            "contentType": e.get("contentType", ""),
                            "timestamp": e.get("timestamp", ""),
                        }
                        for e in entries
                    ]
                }

            if method == "browser.stop_capture":
                capture_id = str(params.get("captureId") or "")
                sess.unregister_network_tap(capture_id)
                return {"ok": True}

            if method == "browser.wait_for_human":
                title = str(params.get("title") or "等待人工完成操作").strip() or "等待人工完成操作"
                instructions = str(params.get("instructions") or "").strip()
                input_fields = params.get("inputFields") if isinstance(params.get("inputFields"), list) else []
                timeout_sec = max(5, min(3600, int(params.get("timeoutSeconds") or 300)))
                if effective_auto_skip_human:
                    _append_log(
                        {
                            "timestamp": utc_now_iso(),
                            "level": "warning",
                            "message": redactor.redact_text(f"试跑模式自动跳过人工介入等待点：{title}"),
                            "fields": {"reason": "dry_run_auto_skip"},
                        },
                        active_stage_id,
                    )
                    return {"skipped": True, "reason": "dry_run_auto_skip", "userInputs": {}}

                if self.hub is None:
                    raise RuntimeError("当前运行器未绑定 SessionHub，无法挂起人工介入等待点。")

                async with sess.execution_lock:
                    page = await _ensure_browser_page()
                    cur_url = page.url

                checkpoint_id = f"cp_{uuid.uuid4().hex[:12]}"
                evt = asyncio.Event()
                res_payload: dict[str, Any] = {}
                stage_label = (
                    stages_by_id[active_stage_id]["label"]
                    if active_stage_id and active_stage_id in stages_by_id
                    else "人工介入"
                )
                cp_prompt = {
                    "checkpointId": checkpoint_id,
                    "title": redactor.redact_text(title),
                    "instructions": redactor.redact_text(instructions),
                    "inputFields": redactor.redact_obj(input_fields),
                    "pageUrl": redactor.redact_text(cur_url),
                    "nodeLabel": redactor.redact_text(str(stage_label)),
                    "timeoutSeconds": timeout_sec,
                    "createdAt": utc_now_iso(),
                }
                self.hub.human_checkpoints[checkpoint_id] = (evt, res_payload)
                self._active_checkpoint_id = checkpoint_id
                sess.awaiting_human = True
                await _notify_checkpoint(cp_prompt)
                await _notify_stage_progress(f"等待人工介入 · {title}")
                if managed_session_id:
                    await self.hub.broadcast_preview_event(
                        managed_session_id,
                        {"type": "checkpoint.waiting", "sessionId": managed_session_id, "checkpoint": cp_prompt},
                    )
                    await self.hub.broadcast(
                        managed_session_id,
                        {"event": "node.waiting_human", "sessionId": managed_session_id, "checkpointPrompt": cp_prompt},
                    )
                if self.broadcaster is not None:
                    with suppress(Exception):
                        self.broadcaster.publish(
                            "tasks",
                            "checkpoint_waiting",
                            entity_id=effective_run_id,
                            meta={"checkpointId": checkpoint_id, "title": cp_prompt["title"]},
                        )
                try:
                    await asyncio.wait_for(evt.wait(), timeout=float(timeout_sec))
                except TimeoutError as exc:
                    raise TimeoutError(f"人工介入等待点「{title}」等待超时（超过 {timeout_sec} 秒）。") from exc
                finally:
                    sess.awaiting_human = False
                    self._active_checkpoint_id = None
                    self.hub.human_checkpoints.pop(checkpoint_id, None)
                    await _notify_checkpoint(None)
                    resolved_action = str(res_payload.get("action") or "timeout")
                    if managed_session_id:
                        await self.hub.broadcast_preview_event(
                            managed_session_id,
                            {
                                "type": "checkpoint.resolved",
                                "sessionId": managed_session_id,
                                "checkpointId": checkpoint_id,
                                "action": resolved_action,
                            },
                        )
                        await self.hub.broadcast(
                            managed_session_id,
                            {
                                "event": "node.resumed",
                                "sessionId": managed_session_id,
                                "checkpointId": checkpoint_id,
                                "action": resolved_action,
                            },
                        )

                action = str(res_payload.get("action") or "resume")
                if action != "resume":
                    raise RuntimeError(f"用户中止了人工介入等待点「{title}」。")
                await _notify_stage_progress(f"继续执行 {stage_label}")
                return {
                    "skipped": False,
                    "action": "resume",
                    "userInputs": dict(res_payload.get("userInputs") or {}),
                }

            # Execution-locked browser operations
            async with sess.execution_lock:
                if method == "browser.block_resources":
                    raw_types = params.get("types") or ["image", "media", "font"]
                    blocked_set = {str(t).strip().lower() for t in raw_types if str(t).strip()}
                    if not sess.is_started:
                        pending = sess._pending_browser_config or {  # noqa: SLF001
                            "ctx_opts": {}, "headers": {}, "cookies": [], "blocked_types": set(), "viewport": None,
                        }
                        pending["blocked_types"] = set(pending.get("blocked_types") or ()) | blocked_set
                        sess._pending_browser_config = pending  # noqa: SLF001
                    else:
                        page = await _ensure_browser_page()
                        await sess.apply_browser_config(page, {"blocked_types": blocked_set})
                    return {"ok": True, "blockedTypes": sorted(blocked_set)}

                if method == "browser.switch_proxy":
                    prof_raw = params.get("profile")
                    spec: ProxySpec | None = None
                    chosen_prof: dict[str, Any] | None = None
                    if prof_raw is not None and str(prof_raw).strip() and str(prof_raw).strip().lower() != "direct":
                        text = str(prof_raw).strip()
                        if "://" in text:
                            spec = parse_proxy_url(text, name="动态切换代理")
                            register_proxy_secrets(redactor, spec=spec)
                        else:
                            prof = await asyncio.to_thread(self.store.resolve_proxy, text)
                            if not prof:
                                raise ValueError(f"找不到或已停用指定的代理配置：{text}")
                            chosen_prof = prof
                            is_dynamic = str(prof.get("sourceType") or "static") == "dynamic_pool"
                            spec = await _resolve_profile_to_spec(
                                prof,
                                session_key=f"browser:{effective_run_id}",
                                force_rotate=is_dynamic,
                            )
                    active_browser_proxy_profile = chosen_prof
                    res = await sess.switch_proxy(
                        spec,
                        apply_scope="browser_only",
                        preserve_state=True,
                        reopen_url=False,
                    )
                    if isinstance(res, dict) and spec is not None and chosen_prof is not None and chosen_prof.get("sourceType") == "dynamic_pool":
                        res = {**res, "leasedEndpoint": format_endpoint_key(spec.host, spec.port)}
                    if cdp_enabled and managed_provider is not None:
                        _register_cdp_url_in_redactor(redactor, getattr(managed_provider, "cdp_ws_url", None))
                    return res

                if method == "browser.rotate_identity":
                    if getattr(sess.provider, "kind", "") != "cloakbrowser":
                        raise ValueError("ctx.browser.rotate_identity() 仅支持 CloakBrowser 运行环境。")
                    prof_raw = params.get("proxyProfile")
                    proxy_arg: Any = _SESSION_UNSET
                    rotated_dynamic_spec: ProxySpec | None = None
                    if prof_raw is not None:
                        text = str(prof_raw).strip()
                        if not text or text.lower() == "direct":
                            proxy_arg = None
                            active_browser_proxy_profile = None
                        elif "://" in text:
                            proxy_arg = parse_proxy_url(text, name="身份轮换代理")
                            register_proxy_secrets(redactor, spec=proxy_arg)
                            active_browser_proxy_profile = None
                        else:
                            prof = await asyncio.to_thread(self.store.resolve_proxy, text)
                            if not prof:
                                raise ValueError(f"找不到或已停用指定的代理配置：{text}")
                            is_dynamic = str(prof.get("sourceType") or "static") == "dynamic_pool"
                            proxy_arg = await _resolve_profile_to_spec(
                                prof,
                                session_key=f"browser:{effective_run_id}",
                                force_rotate=is_dynamic,
                            )
                            active_browser_proxy_profile = prof
                            if is_dynamic:
                                rotated_dynamic_spec = proxy_arg
                    elif (
                        active_browser_proxy_profile is not None
                        and str(active_browser_proxy_profile.get("sourceType") or "static") == "dynamic_pool"
                    ):
                        fresh_prof = await asyncio.to_thread(
                            self.store.resolve_proxy,
                            str(active_browser_proxy_profile.get("id") or ""),
                        )
                        if fresh_prof is not None:
                            proxy_arg = await _resolve_profile_to_spec(
                                fresh_prof,
                                session_key=f"browser:{effective_run_id}",
                                force_rotate=True,
                            )
                            active_browser_proxy_profile = fresh_prof
                            rotated_dynamic_spec = proxy_arg
                    res = await sess.recreate_cloak_identity(
                        fingerprint_override={"seedMode": "random_per_run"},
                        proxy_spec=proxy_arg,
                        force_geoip_refresh=proxy_arg is not _SESSION_UNSET,
                        preserve_state=False,
                        reopen_url=False,
                    )
                    if isinstance(res, dict) and rotated_dynamic_spec is not None:
                        res = {**res, "leasedEndpoint": format_endpoint_key(rotated_dynamic_spec.host, rotated_dynamic_spec.port)}
                    if not preview_started and sess.is_started:
                        await sess.start_preview(effective_run_id)
                        preview_started = True
                    if cdp_enabled and managed_provider is not None:
                        _register_cdp_url_in_redactor(redactor, getattr(managed_provider, "cdp_ws_url", None))
                    return res

                if method == "browser.cdp_endpoint":
                    if not cdp_enabled:
                        raise PermissionError(
                            "当前代码流未开启原生 Playwright CDP 逃生舱（browserCdpEnabled=false）。"
                            "请在流程契约中启用后再调用 ctx.browser.cdp_endpoint() / playwright()。"
                        )
                    if getattr(sess.provider, "kind", "") == "extension-bridge" or getattr(sess.provider, "mode", "") == "connect":
                        raise PermissionError("当前运行环境不支持原生 Playwright CDP 逃生舱。")
                    page = await _ensure_browser_page()
                    ws_url = getattr(sess.provider, "cdp_ws_url", None)
                    if not ws_url:
                        raise RuntimeError("托管浏览器未暴露本地 CDP WebSocket 地址。")
                    _register_cdp_url_in_redactor(redactor, ws_url)
                    pages = sess.list_open_pages()
                    page_idx = pages.index(page) if page in pages else 0
                    return {"wsUrl": ws_url, "currentUrl": page.url, "pageIndex": page_idx}

                # All page-level operations lazily start the browser and live preview
                page = await _ensure_browser_page()

                if method == "browser.goto":
                    raw_url = str(params.get("url") or "").strip()
                    if not raw_url:
                        raise ValueError("ctx.browser.goto 需要提供 url。")
                    target_url = (
                        raw_url
                        if raw_url.startswith(("http://", "https://", "file://", "about:", "data:"))
                        else f"https://{raw_url}"
                    )
                    wait_until = str(params.get("waitUntil") or "domcontentloaded")
                    timeout_ms = max(1000, int(params.get("timeoutMs") or 30000))
                    resp = await page.goto(target_url, wait_until=wait_until, timeout=timeout_ms)  # type: ignore[arg-type]
                    sess.browser_revision += 1
                    return {
                        "url": page.url,
                        "title": await page.title(),
                        "status": resp.status if resp is not None else None,
                    }

                if method == "browser.reload":
                    wait_until = str(params.get("waitUntil") or "domcontentloaded")
                    timeout_ms = max(1000, int(params.get("timeoutMs") or 30000))
                    resp = await page.reload(wait_until=wait_until, timeout=timeout_ms)  # type: ignore[arg-type]
                    sess.browser_revision += 1
                    return {
                        "url": page.url,
                        "title": await page.title(),
                        "status": resp.status if resp is not None else None,
                    }

                if method == "browser.back":
                    timeout_ms = max(1000, int(params.get("timeoutMs") or 15000))
                    await page.go_back(wait_until="domcontentloaded", timeout=timeout_ms)
                    sess.browser_revision += 1
                    return {"url": page.url, "title": await page.title()}

                if method == "browser.url":
                    return {"url": page.url}

                if method == "browser.title":
                    return {"title": await page.title()}

                if method == "browser.new_tab":
                    return await sess.new_tab(
                        url=params.get("url"),
                        wait_until=str(params.get("waitUntil") or "domcontentloaded"),
                        timeout_ms=max(1000, int(params.get("timeoutMs") or 30000)),
                    )

                if method == "browser.switch_tab":
                    target = await sess.switch_tab(int(params.get("index") or 0))
                    return {"index": int(params.get("index") or 0), "url": target.url}

                if method == "browser.close_tab":
                    return await sess.close_tab()

                if method == "browser.wait_for":
                    selector = str(params.get("selector") or "").strip()
                    if not selector:
                        raise ValueError("ctx.browser.wait_for 需要提供 selector。")
                    state = str(params.get("state") or "visible")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 15000))
                    try:
                        await page.locator(selector).first.wait_for(state=state, timeout=timeout_ms)  # type: ignore[arg-type]
                        return {"ok": True}
                    except PlaywrightTimeoutError:
                        return {"ok": False}

                if method == "browser.wait_for_url":
                    pattern = str(params.get("pattern") or "")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 15000))
                    if pattern.startswith("re:"):
                        matcher: Any = re.compile(pattern[3:])
                    elif "*" in pattern:
                        matcher = pattern
                    else:
                        matcher = lambda u, sub=pattern: sub in str(u)
                    await page.wait_for_url(matcher, timeout=timeout_ms)
                    return {"url": page.url}

                if method == "browser.click":
                    selector = str(params.get("selector") or "").strip()
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    force = bool(params.get("force", False))
                    await page.locator(selector).first.click(timeout=timeout_ms, force=force)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.fill":
                    selector = str(params.get("selector") or "").strip()
                    value = str(params.get("value") or "")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    await page.locator(selector).first.fill(value, timeout=timeout_ms)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.type":
                    selector = str(params.get("selector") or "").strip()
                    text_val = str(params.get("text") or "")
                    delay_ms = max(0, int(params.get("delayMs") or 30))
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    loc = page.locator(selector).first
                    await loc.click(timeout=timeout_ms)
                    await loc.press_sequentially(text_val, delay=delay_ms, timeout=timeout_ms)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.press":
                    key = str(params.get("key") or "").strip()
                    selector = params.get("selector")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    if selector:
                        await page.locator(str(selector)).first.press(key, timeout=timeout_ms)
                    else:
                        await page.keyboard.press(key)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.select":
                    selector = str(params.get("selector") or "").strip()
                    value = params.get("value")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    selected = await page.locator(selector).first.select_option(value, timeout=timeout_ms)
                    sess.browser_revision += 1
                    return {"selected": selected}

                if method == "browser.hover":
                    selector = str(params.get("selector") or "").strip()
                    timeout_ms = max(100, int(params.get("timeoutMs") or 10000))
                    await page.locator(selector).first.hover(timeout=timeout_ms)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.scroll":
                    delta_y = float(params.get("deltaY") if params.get("deltaY") is not None else 800)
                    selector = params.get("selector")
                    to_bottom = bool(params.get("toBottom", False))
                    if to_bottom:
                        if selector:
                            await page.locator(str(selector)).first.evaluate(
                                "el => { el.scrollTop = el.scrollHeight; }"
                            )
                        else:
                            await page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
                    else:
                        if selector:
                            await page.locator(str(selector)).first.evaluate(
                                "(el, dy) => { el.scrollTop += dy; }",
                                delta_y,
                            )
                        else:
                            await page.evaluate("(dy) => window.scrollBy(0, dy)", delta_y)
                    sess.browser_revision += 1
                    return {"ok": True}

                if method == "browser.text":
                    selector = str(params.get("selector") or "").strip()
                    timeout_ms = max(100, int(params.get("timeoutMs") or 5000))
                    txt = await page.locator(selector).first.inner_text(timeout=timeout_ms)
                    return {"text": txt}

                if method == "browser.html":
                    selector = params.get("selector")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 5000))
                    if selector:
                        html_val = await page.locator(str(selector)).first.inner_html(timeout=timeout_ms)
                    else:
                        html_val = await page.content()
                    return {"html": html_val}

                if method == "browser.attr":
                    selector = str(params.get("selector") or "").strip()
                    attr_name = str(params.get("name") or "").strip()
                    timeout_ms = max(100, int(params.get("timeoutMs") or 5000))
                    val = await page.locator(selector).first.get_attribute(attr_name, timeout=timeout_ms)
                    return {"value": val}

                if method == "browser.query_all":
                    selector = str(params.get("selector") or "").strip()
                    fields = params.get("fields") if isinstance(params.get("fields"), dict) else None
                    limit = max(1, min(5000, int(params.get("limit") or 200)))
                    items = await page.evaluate(_QUERY_ALL_JS, [selector, fields, limit])
                    return {"items": items if isinstance(items, list) else []}

                if method == "browser.eval":
                    expression = str(params.get("expression") or "")
                    if params.get("hasArg"):
                        val = await page.evaluate(expression, params.get("arg"))
                    else:
                        val = await page.evaluate(expression)
                    return {"value": val}

                if method == "browser.wait_response":
                    url_pattern = str(params.get("urlPattern") or "")
                    timeout_ms = max(100, int(params.get("timeoutMs") or 15000))
                    json_only = bool(params.get("jsonOnly", True))
                    tmp_id = f"wait_{uuid.uuid4().hex[:10]}"
                    tap = sess.register_network_tap(tmp_id, url_pattern, json_only=json_only, max_items=10)
                    try:
                        entry = await tap.wait_entry(timeout_ms=timeout_ms)
                    finally:
                        sess.unregister_network_tap(tmp_id)
                    if entry is None:
                        raise TimeoutError(f"等待匹配 '{url_pattern}' 的响应超时（{timeout_ms}ms）。")
                    return {
                        "url": entry.get("url", ""),
                        "method": entry.get("method", "GET"),
                        "status": entry.get("status"),
                        "headers": sanitize_http_headers(entry.get("headers")),
                        "body": entry.get("body"),
                        "contentType": entry.get("contentType", ""),
                        "timestamp": entry.get("timestamp", ""),
                    }

                if method == "browser.cookies":
                    assert sess.context is not None
                    urls = params.get("urls")
                    raw_cookies = (
                        await sess.context.cookies([str(u) for u in urls])
                        if isinstance(urls, list) and urls
                        else await sess.context.cookies()
                    )
                    secrets_to_redact: list[str] = []
                    for ck in raw_cookies:
                        if isinstance(ck, dict) and is_high_risk_cookie(ck):
                            val = str(ck.get("value") or "")
                            if val:
                                redactor.register(val)
                                secrets_to_redact.append(val)
                    return {"cookies": raw_cookies, "secretsToRedact": secrets_to_redact}

                if method == "browser.set_cookies":
                    assert sess.context is not None
                    raw_cookies = params.get("cookies") or []
                    for ck in raw_cookies:
                        if isinstance(ck, dict) and is_high_risk_cookie(ck):
                            val = str(ck.get("value") or "")
                            if val:
                                redactor.register(val)
                    await sess.context.add_cookies(raw_cookies)
                    return {"ok": True}

                if method == "browser.screenshot":
                    full_page = bool(params.get("fullPage", False))
                    selector = params.get("selector")
                    label = str(params.get("label") or "").strip()
                    if selector:
                        raw_png = await page.locator(str(selector)).first.screenshot(type="png")
                    else:
                        raw_png = await page.screenshot(type="png", full_page=full_page)
                    fname = f"{re.sub(r'[^a-zA-Z0-9_-]', '_', label)[:40] or 'shot'}.png"
                    meta = sess.artifacts.save_bytes(raw_png, fname, mime_type="image/png")
                    return {
                        "path": meta["path"],
                        "bytes": meta["sizeBytes"],
                        "artifactId": meta["artifactId"],
                        "url": meta["url"],
                    }

                raise ValueError(f"Unknown browser RPC method: {method}")

        completion_state: dict[str, Any] = {
            "completed": False,
            "failed": False,
            "result": None,
            "error": None,
            "traceback": None,
            "httpStats": {},
        }

        async def _notify_stage_progress(label: str) -> None:
            safe_label = redactor.redact_text(label)
            safe_stages = redactor.redact_obj(stages)
            safe_datasets = redactor.redact_obj(datasets)
            if self.broadcaster is not None:
                try:
                    self.broadcaster.publish(
                        "tasks",
                        "stage_updated",
                        entity_id=effective_run_id,
                        meta={
                            "ruleId": effective_rule_id,
                            "label": safe_label,
                            "stages": [
                                {
                                    "id": s["id"],
                                    "name": s["name"],
                                    "label": s["label"],
                                    "status": s["status"],
                                    "durationMs": s["durationMs"],
                                    "datasets": s["datasets"],
                                }
                                for s in safe_stages
                            ],
                        },
                    )
                except Exception:
                    pass
            if self.on_progress is not None:
                try:
                    res = self.on_progress(safe_stages, safe_datasets, safe_label)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass

        def _append_log(entry: dict[str, Any], stage_id: str | None) -> None:
            if len(run_logs) < _MAX_RUN_LOGS:
                run_logs.append(entry)
            target_sid = stage_id or active_stage_id
            if target_sid and target_sid in stages_by_id:
                s_logs = stages_by_id[target_sid]["logs"]
                if len(s_logs) < _MAX_STAGE_LOGS:
                    s_logs.append(entry)

        async def _kv_get(namespace: str, key: str) -> dict[str, Any]:
            pair = (namespace, key)
            if dry_run and pair in dry_kv:
                val = dry_kv[pair]
                if val is _DELETED_SENTINEL:
                    return {"found": False, "value": None}
                return {"found": True, "value": val}
            prof, backend = self._open_cache_for_run(dry_run=dry_run)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                found, val, _ = await backend.get(phys_key)
                return {"found": bool(found), "value": val if found else None}
            finally:
                await backend.close()

        async def _kv_set(namespace: str, key: str, value: Any, ttl_seconds: int | None) -> dict[str, Any]:
            if dry_run:
                dry_kv[(namespace, key)] = value
                return {"written": True, "dryRun": True}
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                ttl = 0 if ttl_seconds is None else max(0, int(ttl_seconds))
                # Persistent workflow KV & checkpoints (ttl == 0) are pinned so LRU cache eviction never drops them.
                written = await backend.set(phys_key, value, ttl, condition="always", pinned=(ttl <= 0))
                return {"written": bool(written), "dryRun": False}
            finally:
                await backend.close()

        async def _kv_delete(namespace: str, key: str) -> dict[str, Any]:
            if dry_run:
                dry_kv[(namespace, key)] = _DELETED_SENTINEL
                return {"deleted": 1, "dryRun": True}
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                deleted = await backend.delete(phys_key, by_prefix=False)
                return {"deleted": int(deleted), "dryRun": False}
            finally:
                await backend.close()

        async def _dedupe_check_new(namespace: str, keys: list[str]) -> list[str]:
            unique_keys = list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
            if not unique_keys:
                return []
            overlay = dry_dedupe.get(namespace, set()) if dry_run else set()
            candidates = [k for k in unique_keys if k not in overlay]
            if not candidates:
                return []
            prof, backend = self._open_cache_for_run(dry_run=dry_run)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_keys = [_build_cache_key(prefix, namespace, k, hash_key=True) for k in candidates]
                hits = await backend.exists_many(phys_keys)
                return [k for k, hit in zip(candidates, hits) if not hit]
            finally:
                await backend.close()

        async def _dedupe_commit(namespace: str, keys: list[str], ttl_seconds: int = 0) -> int:
            unique_keys = list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
            if not unique_keys:
                return 0
            if dry_run:
                bucket = dry_dedupe.setdefault(namespace, set())
                before = len(bucket)
                bucket.update(unique_keys)
                return len(bucket) - before
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                ttl = max(0, int(ttl_seconds or 0))
                entries = [(_build_cache_key(prefix, namespace, k, hash_key=True), True, ttl) for k in unique_keys]
                flags = await backend.set_many(entries, if_absent=False)
                return sum(1 for f in flags if f)
            finally:
                await backend.close()

        async def _handle_llm_complete(params: dict[str, Any]) -> dict[str, Any]:
            if self.node_manager is None:
                raise RuntimeError("节点管理器不可用，无法调用大模型服务。")
            profile_id = str(params.get("profile") or "").strip()
            prof = self.node_manager.resolve_profile("ai.llm", profile_id)
            pvals = prof["values"]
            if str(pvals.get("mode") or "reuse_agent") == "reuse_agent":
                agent_cfg = self.node_manager.read_agent_llm_settings()
                base_url = agent_cfg["baseUrl"].rstrip("/")
                api_key = agent_cfg["apiKey"].strip()
                default_model = agent_cfg["model"]
                default_temp = agent_cfg["temperature"]
            else:
                base_url = str(pvals.get("baseUrl") or "https://api.openai.com/v1").rstrip("/")
                api_key = str(pvals.get("apiKey") or "").strip()
                default_model = str(pvals.get("model") or "gpt-4o-mini").strip()
                default_temp = float(pvals.get("defaultTemperature") if pvals.get("defaultTemperature") is not None else 0.2)

            if api_key:
                redactor.register(api_key)

            model = str(params.get("model") or "").strip() or default_model
            temp_raw = params.get("temperature")
            temperature = float(temp_raw) if temp_raw is not None else default_temp
            max_tokens = max(64, int(params.get("maxTokens") or 2048))
            json_mode = bool(params.get("jsonMode"))
            system_prompt = str(params.get("system") or "").strip()
            prompt = str(params.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("ctx.llm.complete 需要提供 prompt。")

            messages: list[dict[str, Any]] = []
            sys_parts = [system_prompt] if system_prompt else []
            if json_mode:
                sys_parts.append("你必须严格输出合法的 JSON 对象或数组，不要包含额外解释性文字。")
            if sys_parts:
                messages.append({"role": "system", "content": "\n\n".join(sys_parts)})
            messages.append({"role": "user", "content": prompt})

            req_payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if json_mode:
                req_payload["response_format"] = {"type": "json_object"}
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            async with httpx.AsyncClient(timeout=90.0, trust_env=False) as client:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=req_payload)
                if resp.status_code == 400 and "response_format" in req_payload:
                    req_payload.pop("response_format", None)
                    resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=req_payload)
                resp.raise_for_status()
                body = resp.json()
            choices = body.get("choices") or []
            content_out = str(choices[0].get("message", {}).get("content") or "") if choices else ""
            parsed_data: Any = None
            if json_mode and content_out.strip():
                parsed_data = json.loads(_strip_json_fences(content_out))
            return {
                "text": content_out,
                "data": parsed_data,
                "model": body.get("model", model),
                "usage": body.get("usage") or {},
            }

        async def _dispatch_rpc(method: str, params: dict[str, Any]) -> Any:
            nonlocal active_stage_id

            if method == "run.bootstrap":
                return {
                    "entryCode": workflow["entryCode"],
                    "inputs": resolved_inputs,
                    "runId": effective_run_id,
                    "flowId": effective_rule_id,
                    "dryRun": dry_run,
                    "mode": effective_mode,
                    "codeModulesDir": str(code_modules_dir),
                    "secretValuesToRedact": collect_secret_values_from_inputs(
                        resolved_inputs,
                        workflow.get("inputs"),
                    ),
                }

            if method == "secrets.get":
                profile_name = str(params.get("profileName") or "").strip()
                if not profile_name:
                    raise ValueError("secret profile 名称不能为空。")
                if not allow_secrets:
                    raise PermissionError(
                        f"未保存的内联试跑禁止读取已存储凭据 '{profile_name}'，请先保存流程并在 requiredSecrets 中声明。"
                    )
                if not allowed_secrets or profile_name not in allowed_secrets:
                    raise PermissionError(
                        f"Code Flow 未在 requiredSecrets 中声明凭据 '{profile_name}'，已拒绝访问。"
                    )
                resolved = await asyncio.to_thread(self.store.resolve_secret_profile, profile_name)
                redactor.register_mapping(resolved)
                return resolved

            if method == "stage.start":
                sid = redactor.redact_text(str(params.get("id") or params.get("name") or f"stage_{len(stages) + 1}"))
                sname = redactor.redact_text(str(params.get("name") or sid))
                slabel = redactor.redact_text(str(params.get("label") or sname))
                started_at = str(params.get("startedAt") or utc_now_iso())
                stage_obj: dict[str, Any] = {
                    "id": sid,
                    "name": sname,
                    "label": slabel,
                    "status": "running",
                    "startedAt": started_at,
                    "finishedAt": None,
                    "durationMs": 0.0,
                    "metrics": {},
                    "datasets": {},
                    "logs": [],
                    "error": None,
                }
                stages.append(stage_obj)
                stages_by_id[sid] = stage_obj
                stage_start_mono[sid] = time.perf_counter()
                active_stage_id = sid
                await _notify_stage_progress(f"正在执行 {slabel}")
                return {"ok": True, "id": sid}

            if method == "stage.finish":
                sid = redactor.redact_text(str(params.get("id") or ""))
                stage_obj = stages_by_id.get(sid)
                if stage_obj is not None:
                    status = str(params.get("status") or "completed")
                    stage_obj["status"] = status
                    stage_obj["finishedAt"] = str(params.get("finishedAt") or utc_now_iso())
                    t0 = stage_start_mono.get(sid)
                    if t0 is not None:
                        stage_obj["durationMs"] = round((time.perf_counter() - t0) * 1000.0, 1)
                    if isinstance(params.get("metrics"), dict):
                        stage_obj["metrics"].update(redactor.redact_obj(params["metrics"]))
                    if params.get("error"):
                        stage_obj["error"] = redactor.redact_text(str(params["error"]))
                    if active_stage_id == sid:
                        active_stage_id = None
                    status_label = "已完成" if status == "completed" else ("已跳过" if status == "skipped" else "执行失败")
                    await _notify_stage_progress(f"{status_label} {stage_obj['label']}")
                return {"ok": True}

            if method == "log.append":
                raw_stage_id = params.get("stageId")
                safe_stage_id = redactor.redact_text(str(raw_stage_id)) if raw_stage_id else None
                entry = {
                    "timestamp": str(params.get("timestamp") or utc_now_iso()),
                    "level": str(params.get("level") or "info").lower(),
                    "message": redactor.redact_text(str(params.get("message") or "")),
                    "fields": redactor.redact_obj(params.get("fields") or {}),
                }
                _append_log(entry, safe_stage_id)
                return {"ok": True}

            if method == "kv.get":
                return await _kv_get(str(params.get("namespace") or "default"), str(params.get("key") or ""))

            if method == "kv.set":
                return await _kv_set(
                    str(params.get("namespace") or "default"),
                    str(params.get("key") or ""),
                    params.get("value"),
                    params.get("ttlSeconds"),
                )

            if method == "kv.delete":
                return await _kv_delete(str(params.get("namespace") or "default"), str(params.get("key") or ""))

            if method == "checkpoint.get":
                ns = str(params.get("namespace") or "").strip() or f"checkpoint:{effective_rule_id}"
                return await _kv_get(ns, str(params.get("name") or ""))

            if method == "checkpoint.set":
                ns = str(params.get("namespace") or "").strip() or f"checkpoint:{effective_rule_id}"
                return await _kv_set(ns, str(params.get("name") or ""), params.get("value"), 0)

            if method == "dedupe.check_new":
                ns = str(params.get("namespace") or "default").strip() or "default"
                keys = [str(k) for k in (params.get("keys") or [])]
                fresh = await _dedupe_check_new(ns, keys)
                return {"freshKeys": fresh}

            if method == "dedupe.commit":
                ns = str(params.get("namespace") or "default").strip() or "default"
                keys = [str(k) for k in (params.get("keys") or [])]
                ttl = int(params.get("ttlSeconds") or 0)
                committed = await _dedupe_commit(ns, keys, ttl_seconds=ttl)
                return {"committed": committed}

            if method == "data.list":
                dataset = str(params.get("dataset") or "").strip()
                if not dataset:
                    raise ValueError("dataset 名称不能为空。")
                limit = max(1, min(1000, int(params.get("limit") or 500)))
                offset = max(0, int(params.get("offset") or 0))
                return await asyncio.to_thread(
                    self.store.list_dataset_payloads,
                    dataset,
                    limit=limit,
                    offset=offset,
                )

            if method == "data.emit":
                dataset = str(params.get("dataset") or "").strip()
                if not dataset:
                    raise ValueError("dataset 名称不能为空。")
                emit_mode = str(params.get("mode") or "full").strip().lower()
                if emit_mode not in ("full", "incremental"):
                    raise ValueError("emit mode 必须为 'full' 或 'incremental'。")
                items_in = params.get("items") or []
                if not isinstance(items_in, list):
                    items_in = [items_in]
                # Scrub any registered secrets BEFORE persisting to Data Center or dataset previews.
                items_in = redactor.redact_obj(items_in)
                bkey_field = params.get("businessKeyField")
                explicit_bkeys = (
                    redactor.redact_obj(params.get("businessKeys"))
                    if isinstance(params.get("businessKeys"), list)
                    else None
                )
                dkey_field = params.get("dedupeKeyField") or bkey_field
                explicit_dkeys = (
                    redactor.redact_obj(params.get("dedupeKeys"))
                    if isinstance(params.get("dedupeKeys"), list)
                    else explicit_bkeys
                )
                dedupe_ns = str(params.get("dedupeNamespace") or "").strip() or f"dataset:{dataset}"
                raw_stage_id = params.get("stageId")
                stage_id = (redactor.redact_text(str(raw_stage_id)) if raw_stage_id else None) or active_stage_id
                received_count = len(items_in)

                # Normalize business keys & dedupe keys per item
                normalized_items: list[tuple[Any, str | None, str | None]] = []
                for idx, item in enumerate(items_in):
                    exp_bk = explicit_bkeys[idx] if isinstance(explicit_bkeys, list) and idx < len(explicit_bkeys) else None
                    bk = self.store._normalize_business_key(item, dedupe_key=bkey_field, explicit_key=exp_bk)  # noqa: SLF001
                    exp_dk = explicit_dkeys[idx] if isinstance(explicit_dkeys, list) and idx < len(explicit_dkeys) else None
                    dk = (
                        self.store._normalize_business_key(item, dedupe_key=dkey_field, explicit_key=exp_dk)  # noqa: SLF001
                        if (params.get("dedupeKeyField") or isinstance(params.get("dedupeKeys"), list))
                        else bk
                    )
                    normalized_items.append((item, bk, dk))

                skipped_count = 0
                if emit_mode == "incremental":
                    keyed_list = [dk for _, _, dk in normalized_items if dk is not None]
                    fresh_key_set = set(await _dedupe_check_new(dedupe_ns, keyed_list)) if keyed_list else set()
                    seen_in_batch: set[str] = set()
                    fresh_pairs: list[tuple[Any, str | None, str | None]] = []
                    for item, bk, dk in normalized_items:
                        if dk is not None:
                            if dk not in fresh_key_set or dk in seen_in_batch:
                                skipped_count += 1
                                continue
                            seen_in_batch.add(dk)
                        fresh_pairs.append((item, bk, dk))
                else:
                    fresh_pairs = normalized_items

                fresh_items = [item for item, _, _ in fresh_pairs]
                fresh_bkeys = [bk for _, bk, _ in fresh_pairs]
                fresh_dkeys = [dk for _, _, dk in fresh_pairs]
                non_null_dkeys = [dk for dk in fresh_dkeys if dk is not None]

                if dry_run:
                    if non_null_dkeys:
                        await _dedupe_commit(dedupe_ns, non_null_dkeys, ttl_seconds=0)
                    ds_bucket = datasets.setdefault(dataset, [])
                    if len(ds_bucket) < _MAX_DATASET_SNAPSHOT_ROWS:
                        ds_bucket.extend(fresh_items[: _MAX_DATASET_SNAPSHOT_ROWS - len(ds_bucket)])
                    dataset_counts[dataset] = dataset_counts.get(dataset, 0) + len(fresh_items)
                    self.live_total_rows = sum(dataset_counts.values())
                    emit_summary = {
                        "dataset": dataset,
                        "mode": emit_mode,
                        "received": received_count,
                        "inserted": len(fresh_items),
                        "deduped": 0,
                        "skipped": skipped_count,
                        "dryRun": True,
                        "sample": fresh_items[:3],
                    }
                else:
                    # Prepare cache refs so Data Center record deletion can purge dedupe keys
                    cache_refs_per_item: list[list[dict[str, Any]]] = []
                    cache_prof_id = ""
                    cache_prof_name = ""
                    cache_driver = "sqlite_local"
                    cache_prefix = "geefox"
                    if self.node_manager is not None:
                        try:
                            cprof = self.node_manager.resolve_profile("builtin.cache", "")
                            cvals = cprof.get("values") or {}
                            cache_prof_id = str(cprof.get("id") or "")
                            cache_prof_name = str(cprof.get("name") or "")
                            cache_driver = str(cvals.get("driver") or "sqlite_local")
                            cache_prefix = str(cvals.get("keyPrefix") or "geefox")
                        except Exception:
                            pass
                    for dk in fresh_dkeys:
                        if dk is not None:
                            phys_k = _build_cache_key(cache_prefix, dedupe_ns, dk, hash_key=True)
                            cache_refs_per_item.append([
                                {
                                    "profileId": cache_prof_id,
                                    "profileName": cache_prof_name,
                                    "driver": cache_driver,
                                    "namespace": dedupe_ns,
                                    "key": phys_k,
                                    "rawKey": dk,
                                    "nodeId": str(stage_id or "code_flow"),
                                }
                            ])
                        else:
                            cache_refs_per_item.append([])

                    # 1. Persist idempotently to Data Center with dataset-scoped dedup FIRST!
                    storage_dest = self.store.active_storage_summary()
                    persist_res = await asyncio.to_thread(
                        self.store.record_emitted_items,
                        run_id=effective_run_id,
                        rule_id=effective_rule_id,
                        rule_name=effective_rule_name,
                        schedule_id=schedule_id,
                        trigger_source=trigger_source,
                        node_id=str(stage_id or "code_flow"),
                        dataset_name=dataset,
                        items=fresh_items,
                        deliveries=[
                            {
                                "kind": "local_db",
                                "label": "数据中心入库",
                                "status": "ok",
                                "count": len(fresh_items),
                                "destination": storage_dest,
                            }
                        ]
                        if fresh_items
                        else [],
                        cache_refs_per_item=cache_refs_per_item,
                        dedupe_key=bkey_field,
                        business_keys=fresh_bkeys,
                        dedup_scope="dataset",
                    )

                    # Optional test/fault-injection hook right after DB persistence, BEFORE dedupe commit
                    if self.emit_hook_after_persist is not None:
                        hook_res = self.emit_hook_after_persist(dataset, fresh_items, persist_res)
                        if asyncio.iscoroutine(hook_res):
                            await hook_res

                    # 2. ONLY AFTER DB persistence succeeds: commit dedupe keys!
                    if non_null_dkeys:
                        await _dedupe_commit(dedupe_ns, non_null_dkeys, ttl_seconds=0)

                    # 3. Trigger Product Intel ingestion callback with exact 1-to-1 persisted (record_id, item) pairs
                    persisted_pairs = list(persist_res.get("persistedPairs") or [])
                    if persisted_pairs:
                        aligned_ids = [str(rid) for rid, _ in persisted_pairs]
                        aligned_items = [it for _, it in persisted_pairs]
                    else:
                        aligned_ids = list(persist_res.get("recordIds") or [])
                        aligned_items = list(persist_res.get("persistedItems") or fresh_items[: len(aligned_ids)])
                    if self.pi_service is not None and aligned_ids:
                        try:
                            await asyncio.to_thread(
                                self.pi_service.on_records_persisted,
                                dataset_name=dataset,
                                rule_id=effective_rule_id,
                                record_ids=aligned_ids,
                                items=aligned_items,
                            )
                        except Exception:
                            log.exception(
                                "Product Intel on_records_persisted callback failed (dataset=%s, rule_id=%s, count=%d)",
                                dataset,
                                effective_rule_id,
                                len(aligned_ids),
                            )

                    ds_bucket = datasets.setdefault(dataset, [])
                    if len(ds_bucket) < _MAX_DATASET_SNAPSHOT_ROWS:
                        ds_bucket.extend(fresh_items[: _MAX_DATASET_SNAPSHOT_ROWS - len(ds_bucket)])
                    persisted_count = int(persist_res.get("persistedCount") or 0)
                    dataset_counts[dataset] = dataset_counts.get(dataset, 0) + persisted_count
                    self.live_total_rows = sum(dataset_counts.values())

                    emit_summary = {
                        "dataset": dataset,
                        "mode": emit_mode,
                        "received": received_count,
                        "inserted": int(persist_res.get("insertedCount") or 0),
                        "deduped": int(persist_res.get("dedupedCount") or 0),
                        "skipped": skipped_count,
                        "dryRun": False,
                    }

                # Attach / accumulate dataset summary on active stage
                if stage_id and stage_id in stages_by_id:
                    stage_ds = stages_by_id[stage_id]["datasets"].setdefault(
                        dataset,
                        {"received": 0, "inserted": 0, "deduped": 0, "skipped": 0, "mode": emit_mode, "dryRun": dry_run},
                    )
                    stage_ds["received"] += int(emit_summary["received"])
                    stage_ds["inserted"] += int(emit_summary["inserted"])
                    stage_ds["deduped"] += int(emit_summary["deduped"])
                    stage_ds["skipped"] += int(emit_summary["skipped"])
                    stage_ds["mode"] = emit_mode
                return emit_summary

            if method == "proxy.resolve":
                prof_name = str(params.get("profile") or "").strip()
                force_rotate = bool(params.get("forceRotate", False))
                req_session_key = str(params.get("sessionKey") or "").strip()
                if prof_name.lower() == "direct":
                    return {
                        "proxyUrl": None,
                        "sourceType": "direct",
                        "rotationPolicy": None,
                        "profileId": None,
                    }
                proxy_dict: dict[str, Any] | None = None
                if prof_name:
                    proxy_dict = await asyncio.to_thread(self.store.resolve_proxy, prof_name)
                elif self.proxy_context is not None and isinstance(self.proxy_context.default_override, dict):
                    ov = self.proxy_context.default_override
                    if ov.get("direct") is True:
                        return {
                            "proxyUrl": None,
                            "sourceType": "direct",
                            "rotationPolicy": None,
                            "profileId": None,
                        }
                    proxy_dict = ov
                if not proxy_dict:
                    return {
                        "proxyUrl": None,
                        "sourceType": None,
                        "rotationPolicy": None,
                        "profileId": None,
                    }
                source_type = str(proxy_dict.get("sourceType") or "static")
                profile_id = str(proxy_dict.get("id") or "") or None
                if source_type == "dynamic_pool":
                    pool_cfg = proxy_dict.get("poolConfig") if isinstance(proxy_dict.get("poolConfig"), dict) else {}
                    rotation_policy = str(pool_cfg.get("rotationPolicy") or "sticky_session")
                    eff_session_key = req_session_key or f"http:{effective_run_id}:{profile_id or 'default'}"
                    spec = await _resolve_profile_to_spec(
                        proxy_dict,
                        session_key=eff_session_key,
                        force_rotate=force_rotate,
                    )
                    return {
                        "proxyUrl": await _expose_spec_for_worker(spec),
                        "sourceType": "dynamic_pool",
                        "rotationPolicy": rotation_policy,
                        "profileId": profile_id,
                    }
                spec = ProxySpec.from_dict(proxy_dict)
                register_proxy_secrets(redactor, profile=proxy_dict, spec=spec)
                return {
                    "proxyUrl": await _expose_spec_for_worker(spec),
                    "sourceType": "static",
                    "rotationPolicy": None,
                    "profileId": profile_id,
                }

            if method == "proxy.report_failure":
                target_pid = str(params.get("profileId") or "").strip()
                prof_name = str(params.get("profile") or "").strip()
                if not target_pid and prof_name and prof_name.lower() != "direct":
                    resolved_p = await asyncio.to_thread(self.store.resolve_proxy, prof_name)
                    if isinstance(resolved_p, dict):
                        target_pid = str(resolved_p.get("id") or "").strip()
                if not target_pid and self.proxy_context is not None and isinstance(self.proxy_context.default_override, dict):
                    target_pid = str(self.proxy_context.default_override.get("id") or "").strip()
                raw_proxy_url = str(params.get("proxyUrl") or "").strip()
                proxy_url_str = bridge_url_to_endpoint.get(raw_proxy_url, raw_proxy_url)
                reason_str = str(params.get("reason") or "").strip()
                evicted = False
                if target_pid and proxy_url_str:
                    if self.dynamic_proxy_pool is not None:
                        evicted = self.dynamic_proxy_pool.report_failure(target_pid, proxy_url_str, reason=reason_str)
                    elif self.proxy_context is not None and self.proxy_context.report_failure is not None:
                        evicted = bool(self.proxy_context.report_failure(target_pid, proxy_url_str, reason_str))
                if evicted and raw_proxy_url in bridge_url_to_key:
                    bkey = bridge_url_to_key.pop(raw_proxy_url, None)
                    bridge_url_to_endpoint.pop(raw_proxy_url, None)
                    if bkey:
                        stale_bridge = relay_bridges.pop(bkey, None)
                        if stale_bridge is not None:
                            with suppress(Exception):
                                await stale_bridge.close()
                return {
                    "ok": True,
                    "evicted": evicted,
                    "profileId": target_pid or None,
                }

            if method == "db.query":
                node = GFlowNode(
                    id="rpc_db_query",
                    slug="rpc_db_query",
                    type="io.database",
                    label="ctx.db.query",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "query",
                        "sql": str(params.get("sql") or ""),
                        "params": params.get("params") if params.get("params") is not None else [],
                    },
                )
                return await exec_io_database(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "db.upsert_batch":
                node = GFlowNode(
                    id="rpc_db_upsert",
                    slug="rpc_db_upsert",
                    type="io.database",
                    label="ctx.db.upsert_batch",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "upsertBatch",
                        "table": str(params.get("table") or ""),
                        "items": params.get("rows") or [],
                        "conflictKeys": params.get("conflictKeys") or [],
                    },
                )
                res = await exec_io_database(node, proxy_session, proxy_scope, node_manager=self.node_manager)
                if dry_run and isinstance(res, dict):
                    res.setdefault("dryRun", True)
                return res

            if method == "llm.complete":
                return await _handle_llm_complete(params)

            if method == "ocr.recognize":
                ocr_cfg: dict[str, Any] = {
                    "profileId": str(params.get("profile") or ""),
                    "sourceType": "base64",
                    "base64Data": str(params.get("imageBase64") or ""),
                }
                if params.get("language"):
                    ocr_cfg["language"] = str(params["language"])
                node = GFlowNode(
                    id="rpc_ocr",
                    slug="rpc_ocr",
                    type="doc.ocr",
                    label="ctx.ocr.recognize",
                    config=ocr_cfg,
                )
                return await exec_doc_ocr(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "file.read_text":
                node = GFlowNode(
                    id="rpc_file_read",
                    slug="rpc_file_read",
                    type="io.file",
                    label="ctx.file.read_text",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "readText",
                        "path": str(params.get("relPath") or ""),
                        "encoding": str(params.get("encoding") or "utf-8"),
                    },
                )
                return await exec_io_file(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "file.write_text":
                node = GFlowNode(
                    id="rpc_file_write",
                    slug="rpc_file_write",
                    type="io.file",
                    label="ctx.file.write_text",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "writeText",
                        "path": str(params.get("relPath") or ""),
                        "content": str(params.get("content") or ""),
                        "encoding": str(params.get("encoding") or "utf-8"),
                    },
                )
                res = await exec_io_file(node, proxy_session, proxy_scope, node_manager=self.node_manager)
                if dry_run and isinstance(res, dict):
                    res.setdefault("dryRun", True)
                return res

            if method.startswith("browser."):
                return await _handle_browser_rpc(method, params)

            if method == "run.complete":
                completion_state["completed"] = True
                completion_state["result"] = redactor.redact_obj(params.get("result"))
                if isinstance(params.get("httpStats"), dict):
                    completion_state["httpStats"] = params["httpStats"]
                return {"ok": True}

            if method == "run.fail":
                completion_state["failed"] = True
                completion_state["error"] = redactor.redact_text(str(params.get("error") or "Code Flow failed"))
                completion_state["traceback"] = redactor.redact_text(str(params.get("traceback") or ""))
                if isinstance(params.get("httpStats"), dict):
                    completion_state["httpStats"] = params["httpStats"]
                return {"ok": True}

            raise ValueError(f"Unknown RPC method: {method}")

        rpc_token = secrets.token_hex(32)
        expected_auth = f"Bearer {rpc_token}"
        active_rpc_tasks: set[asyncio.Task[Any]] = set()
        active_rpc_writers: set[asyncio.StreamWriter] = set()

        async def _send_http_response(
            writer: asyncio.StreamWriter,
            status_code: int,
            reason: str,
            body_obj: dict[str, Any],
            *,
            keep_alive: bool = False,
        ) -> None:
            raw_body = json.dumps(body_obj, ensure_ascii=False, default=str).encode("utf-8")
            conn_hdr = "keep-alive" if keep_alive else "close"
            head = (
                f"HTTP/1.1 {status_code} {reason}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(raw_body)}\r\n"
                f"Connection: {conn_hdr}\r\n"
                f"\r\n"
            ).encode("ascii")
            writer.write(head + raw_body)
            await writer.drain()

        async def _handle_rpc_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            cur_task = asyncio.current_task()
            if cur_task is not None:
                active_rpc_tasks.add(cur_task)
            active_rpc_writers.add(writer)
            try:
                while not self._rpc_token_revoked:
                    try:
                        header_bytes = await asyncio.wait_for(
                            reader.readuntil(b"\r\n\r\n"),
                            timeout=_RPC_HEADER_TIMEOUT_SEC,
                        )
                    except (asyncio.IncompleteReadError, ConnectionResetError, asyncio.TimeoutError, asyncio.LimitOverrunError):
                        break
                    header_text = header_bytes.decode("latin-1", errors="replace")
                    lines = header_text.split("\r\n")
                    if not lines:
                        break
                    req_parts = lines[0].split(" ")
                    if len(req_parts) < 2:
                        await _send_http_response(writer, 400, "Bad Request", {"ok": False, "error": "Malformed request"})
                        break
                    http_method, req_path = req_parts[0].upper(), req_parts[1]
                    headers: dict[str, str] = {}
                    for line in lines[1:]:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            headers[k.strip().lower()] = v.strip()

                    # Verify Bearer token BEFORE reading request body or Content-Length bytes!
                    auth_hdr = headers.get("authorization", "")
                    if self._rpc_token_revoked or not hmac.compare_digest(auth_hdr, expected_auth):
                        await _send_http_response(writer, 401, "Unauthorized", {"ok": False, "error": "Unauthorized"})
                        break

                    if http_method != "POST" or req_path != "/rpc":
                        await _send_http_response(writer, 404, "Not Found", {"ok": False, "error": "Not Found"})
                        break

                    try:
                        content_len = int(headers.get("content-length") or "0")
                        if content_len < 0:
                            raise ValueError("negative content-length")
                    except ValueError:
                        await _send_http_response(writer, 400, "Bad Request", {"ok": False, "error": "Invalid Content-Length"})
                        break

                    if content_len > _RPC_MAX_BODY_BYTES:
                        await _send_http_response(
                            writer,
                            413,
                            "Payload Too Large",
                            {"ok": False, "error": f"RPC payload exceeds {_RPC_MAX_BODY_BYTES} bytes limit"},
                        )
                        break

                    try:
                        body_bytes = (
                            await asyncio.wait_for(reader.readexactly(content_len), timeout=_RPC_BODY_TIMEOUT_SEC)
                            if content_len > 0
                            else b""
                        )
                    except (asyncio.IncompleteReadError, ConnectionResetError, asyncio.TimeoutError):
                        break

                    if self._rpc_token_revoked:
                        await _send_http_response(writer, 401, "Unauthorized", {"ok": False, "error": "Run ended"})
                        break

                    keep_alive = headers.get("connection", "").lower() != "close"

                    try:
                        req_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                        method_name = str(req_json.get("method") or "")
                        rpc_params = req_json.get("params") if isinstance(req_json.get("params"), dict) else {}
                        result_val = await _dispatch_rpc(method_name, rpc_params)
                        await _send_http_response(
                            writer,
                            200,
                            "OK",
                            {"ok": True, "result": result_val},
                            keep_alive=keep_alive and not self._rpc_token_revoked,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        err_msg = redactor.redact_text(str(exc))
                        await _send_http_response(
                            writer,
                            200,
                            "OK",
                            {"ok": False, "error": err_msg, "errorType": type(exc).__name__},
                            keep_alive=keep_alive and not self._rpc_token_revoked,
                        )
                    if not keep_alive:
                        break
            except asyncio.CancelledError:
                pass
            except Exception:
                log.debug("Loopback RPC client handler closed with exception", exc_info=True)
            finally:
                active_rpc_writers.discard(writer)
                if cur_task is not None:
                    active_rpc_tasks.discard(cur_task)
                with suppress(Exception):
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

        rpc_server: asyncio.AbstractServer | None = None
        t0 = time.perf_counter()
        stdout_task: asyncio.Task[None] | None = None
        stderr_task: asyncio.Task[None] | None = None
        proc: asyncio.subprocess.Process | None = None
        pgid: int | None = None

        async def _pump_stream(stream: asyncio.StreamReader | None, level: str) -> None:
            if stream is None:
                return
            buf = bytearray()
            discarding = False

            def _emit_line(raw_line: bytes, truncated: bool = False) -> None:
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not text:
                    return
                if truncated:
                    text = f"{text}... [truncated]"
                redacted = redactor.redact_text(text[:4000])
                _append_log(
                    {
                        "timestamp": utc_now_iso(),
                        "level": level,
                        "message": redacted,
                        "fields": {"stream": "stderr" if level == "error" else "stdout"},
                    },
                    None,
                )

            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                start = 0
                while start < len(chunk):
                    nl = chunk.find(b"\n", start)
                    if nl == -1:
                        piece = chunk[start:]
                        if not discarding:
                            rem = _STREAM_LINE_CAP_BYTES - len(buf)
                            if len(piece) <= rem:
                                buf.extend(piece)
                            else:
                                buf.extend(piece[:rem])
                                discarding = True
                        break
                    piece = chunk[start:nl]
                    if not discarding:
                        rem = _STREAM_LINE_CAP_BYTES - len(buf)
                        if len(piece) <= rem:
                            buf.extend(piece)
                            _emit_line(bytes(buf), truncated=False)
                        else:
                            buf.extend(piece[:rem])
                            _emit_line(bytes(buf), truncated=True)
                    else:
                        _emit_line(bytes(buf), truncated=True)
                    buf.clear()
                    discarding = False
                    start = nl + 1
            if buf:
                _emit_line(bytes(buf), truncated=discarding)

        try:
            if managed_session is not None and managed_session_id and self.hub is not None:
                async with self.hub.lock:
                    self.hub.sessions[managed_session_id] = managed_session
                    activity = self.hub.activity.setdefault(managed_session_id, SessionActivity())
                    activity.pending += 1

            rpc_server = await asyncio.start_server(_handle_rpc_client, "127.0.0.1", 0, limit=1024 * 1024)
            sock = rpc_server.sockets[0]
            rpc_port = sock.getsockname()[1]
            rpc_url = f"http://127.0.0.1:{rpc_port}/rpc"

            worker_env: dict[str, str] = {}
            for k in (
                "PATH",
                "HOME",
                "USER",
                "LANG",
                "LC_ALL",
                "TZ",
                "VIRTUAL_ENV",
                "SSL_CERT_FILE",
                "REQUESTS_CA_BUNDLE",
                "TMPDIR",
                "TEMP",
                "TMP",
                "SYSTEMROOT",
            ):
                if k in os.environ:
                    worker_env[k] = os.environ[k]
            if os.environ.get("PRODUCT_HUB_ALLOW_LOCAL_TEST_URL") == "1":
                worker_env["PRODUCT_HUB_ALLOW_LOCAL_TEST_URL"] = "1"
            existing_py = os.environ.get("PYTHONPATH", "")
            py_parts = [str(code_modules_dir), str(_REPO_ROOT)]
            if existing_py:
                py_parts.append(existing_py)
            worker_env["PYTHONPATH"] = os.pathsep.join(py_parts)
            worker_env["PYTHONUNBUFFERED"] = "1"
            worker_env["PYTHONDONTWRITEBYTECODE"] = "1"
            worker_env["PH_RPC_URL"] = rpc_url
            worker_env["PH_RPC_TOKEN"] = rpc_token

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-B",
                "-u",
                str(_WORKER_SCRIPT),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=worker_env,
                start_new_session=(sys.platform != "win32"),
            )
            pgid = proc.pid if (sys.platform != "win32" and proc.pid) else None
            self._proc = proc
            self._pgid = pgid
            stdout_task = asyncio.create_task(_pump_stream(proc.stdout, "info"))
            stderr_task = asyncio.create_task(_pump_stream(proc.stderr, "error"))

            if self._stop_requested:
                await terminate_process_group(proc, pgid=pgid)
            else:
                try:
                    await _wait_for_leader_exit(proc, timeout=effective_timeout if effective_timeout > 0 else None)
                except asyncio.TimeoutError:
                    self._rpc_token_revoked = True
                    await terminate_process_group(proc, pgid=pgid)
                    completion_state["failed"] = True
                    completion_state["error"] = f"Code Flow 执行超时（超过 {effective_timeout:g} 秒），已强制终止工作进程。"

            # Always kill any surviving grandchildren in the worker's process group before
            # waiting for stdout/stderr EOF and transport teardown so daemonized children
            # cannot survive or hold pipes open.
            self._rpc_token_revoked = True
            if sys.platform != "win32" and pgid:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(pgid, signal.SIGKILL)
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=2.0)

            pump_tasks = [t for t in (stdout_task, stderr_task) if t is not None]
            if pump_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*pump_tasks, return_exceptions=True), timeout=2.0)
                except asyncio.TimeoutError:
                    for t in pump_tasks:
                        if not t.done():
                            t.cancel()
                    with suppress(Exception):
                        await asyncio.wait_for(asyncio.gather(*pump_tasks, return_exceptions=True), timeout=1.0)

            duration_ms = (time.perf_counter() - t0) * 1000.0
            if self._stop_requested:
                status = "stopped"
                err_msg = None
            elif completion_state["completed"] and proc.returncode == 0:
                status = "completed"
                err_msg = None
            else:
                status = "failed"
                err_msg = completion_state.get("error") or f"工作进程异常退出（exit code={proc.returncode}）。"
                safe_err = redactor.redact_text(err_msg)
                # Mark any still-running stage as failed
                for s in stages:
                    if s.get("status") == "running":
                        s["status"] = "failed"
                        s["finishedAt"] = utc_now_iso()
                        s["error"] = safe_err

            return CodeFlowRunResult(
                runId=effective_run_id,
                ruleId=effective_rule_id,
                status=status,
                durationMs=round(duration_ms, 1),
                error=redactor.redact_text(err_msg) if err_msg else None,
                traceback=redactor.redact_text(completion_state["traceback"]) if completion_state.get("traceback") else None,
                result=redactor.redact_obj(completion_state.get("result")),
                stages=redactor.redact_obj(stages),
                datasets=redactor.redact_obj(datasets),
                datasetCounts=dict(dataset_counts),
                totalRows=sum(dataset_counts.values()),
                logs=redactor.redact_obj(run_logs),
                dryRun=dry_run,
                httpStats=dict(completion_state.get("httpStats") or {}),
                sessionId=managed_session_id,
            )
        except asyncio.CancelledError:
            self._rpc_token_revoked = True
            await terminate_process_group(proc, pgid=pgid)
            raise
        finally:
            self._rpc_token_revoked = True
            if self._active_checkpoint_id and self.hub is not None:
                self.hub.resolve_human_checkpoint(self._active_checkpoint_id, action="cancel")
            self._active_checkpoint_id = None
            esc_task = self._kill_escalation_task
            self._kill_escalation_task = None
            if esc_task is not None and not esc_task.done():
                esc_task.cancel()
                with suppress(Exception):
                    await esc_task
            self._proc = None
            self._pgid = None
            if proc is not None or pgid is not None:
                await terminate_process_group(proc, pgid=pgid)
            for t in (stdout_task, stderr_task):
                if t is not None and not t.done():
                    t.cancel()
            if rpc_server is not None:
                rpc_server.close()
            for w in list(active_rpc_writers):
                with suppress(Exception):
                    w.close()
            for rpc_t in list(active_rpc_tasks):
                if not rpc_t.done():
                    rpc_t.cancel()
            if active_rpc_tasks:
                with suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*list(active_rpc_tasks), return_exceptions=True),
                        timeout=2.0,
                    )
            if rpc_server is not None:
                with suppress(Exception):
                    await asyncio.wait_for(rpc_server.wait_closed(), timeout=2.0)
            # Guaranteed managed browser teardown (zero zombie browsers)
            if managed_session is not None:
                managed_session.awaiting_human = False
                managed_session.clear_preview_source(effective_run_id)
                if self.hub is not None and managed_session_id:
                    async with self.hub.lock:
                        if self.hub.sessions.get(managed_session_id) is managed_session:
                            self.hub.sessions.pop(managed_session_id, None)
                        self.hub.activity.pop(managed_session_id, None)
                    with suppress(Exception):
                        await self.hub.broadcast_preview_event(
                            managed_session_id,
                            {"type": "session.ended", "sessionId": managed_session_id},
                        )
                    with suppress(Exception):
                        await self.hub.broadcast(
                            managed_session_id,
                            {
                                "event": "browser.reclaimed",
                                "sessionId": managed_session_id,
                                "generation": managed_session.generation,
                            },
                        )
                try:
                    await asyncio.wait_for(managed_session.close(), timeout=15.0)
                except Exception:
                    # Bounded fallback: force-kill any underlying CDP browser process if graceful close timed out
                    prof = getattr(managed_provider, "_profile", None)
                    cdp_proc = getattr(prof, "cdp_process", None) if prof is not None else None
                    if cdp_proc is not None and cdp_proc.returncode is None:
                        with suppress(Exception):
                            cdp_proc.kill()
                        with suppress(Exception):
                            await asyncio.wait_for(cdp_proc.wait(), timeout=2.0)
                    with suppress(Exception):
                        await asyncio.wait_for(managed_provider.close(), timeout=3.0)
            if ephemeral_artifact_dir is not None:
                shutil.rmtree(ephemeral_artifact_dir, ignore_errors=True)
            # Clean up any dry-run temporary file sandboxes created by ctx.file.write_text
            sandbox_dirs = getattr(proxy_scope.state_store, "_dryrun_sandbox_dirs", None)
            if sandbox_dirs:
                for d in list(sandbox_dirs):
                    shutil.rmtree(d, ignore_errors=True)
            for br in list(relay_bridges.values()):
                with suppress(Exception):
                    await br.close()
            relay_bridges.clear()
            if self.dynamic_proxy_pool is not None:
                with suppress(Exception):
                    self.dynamic_proxy_pool.release_sessions_by_prefixes(
                        (f"browser:{effective_run_id}", f"http:{effective_run_id}:")
                    )
            with suppress(Exception):
                await proxy_session.close()
