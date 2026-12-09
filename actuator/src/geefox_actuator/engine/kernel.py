"""Core ExecutionKernel (`ActuatorRunner`) for GFlow IR v1."""

from __future__ import annotations

import asyncio
import base64
from contextlib import AsyncExitStack, suppress
import json
import random
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from geefox_actuator.browser.locator import resolve_smart_locator
from geefox_actuator.browser.provider import NoBrowserProvider
from geefox_actuator.browser.proxy import ProxySpec, parse_proxy_url, resolve_proxy_spec_from_context
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.compiler import (
    CompiledWorkflow,
    LoopBreakSignal,
    LoopContinueSignal,
    compile_workflow,
    workflow_requires_browser,
)
from geefox_actuator.engine.debug import StepCheckpoint, StepReplayError, inspect_step_inputs
from geefox_actuator.engine.nodes.ai_doc_nodes import (
    exec_ai_llm,
    exec_doc_ocr,
    exec_doc_parse,
    exec_product_extract_and_group,
)
from geefox_actuator.engine.nodes.cache_nodes import exec_io_cache
from geefox_actuator.engine.nodes.cloak_nodes import (
    _parse_optional_seed,
    assert_cloak_provider,
    ensure_cloak_engine,
    exec_cloak_fingerprint_probe,
    exec_cloak_human_action,
    exec_cloak_identity_switch,
    normalize_webrtc_mode,
    parse_swarm_seeds,
    parse_swarm_string_list,
    resolve_cloak_vault,
    resolve_swarm_concurrency_cap,
    resolve_swarm_platform,
)
from geefox_actuator.engine.nodes.context_nodes import (
    exec_flow_start,
    exec_page_emulate,
    exec_page_navigate,
    exec_page_network_tap,
    exec_page_storage,
    resolve_navigation_url,
)
from geefox_actuator.engine.nodes.control_nodes import canonical_loop_mode, eval_branch_condition, trigger_loop_exit
from geefox_actuator.engine.output_sinks import OutputEmitContext
from geefox_actuator.engine.nodes.data_nodes import (
    _unwrap_items_if_envelope,
    exec_code_script,
    exec_data_batch,
    exec_data_text_parse,
    exec_data_transform,
    exec_output_emit,
)
from geefox_actuator.engine.nodes.extract_nodes import (
    exec_extract_api_tap,
    exec_extract_element_info,
    exec_extract_media,
    exec_extract_scalar,
    exec_extract_structured,
    exec_extract_table,
)
from geefox_actuator.engine.nodes.interact_nodes import (
    exec_interact_click,
    exec_interact_dom_patch,
    exec_interact_focus,
    exec_interact_form,
    exec_interact_input,
    exec_interact_keyboard,
    exec_interact_pointer,
    exec_interact_scroll_mouse,
)
from geefox_actuator.engine.nodes.network_nodes import exec_net_http_request, exec_net_notify, exec_net_proxy
from geefox_actuator.engine.nodes.storage_system_nodes import exec_io_database, exec_io_file, exec_system_shell
from geefox_actuator.engine.nodes.wait_nodes import exec_wait_assert, exec_wait_until
from geefox_actuator.engine.custom_nodes import (
    exec_http_template_node,
    exec_python_handler_node,
    resolve_custom_profile,
)
from geefox_actuator.engine.resolver import evaluate_safe_expression, resolve_value
from geefox_actuator.engine.scope import ExecutionScope, StateStore
from geefox_actuator.engine.step_context import StepBoundary, StepHistory, StepReached, parent_scopes, step_path, step_signature
from geefox_actuator.models.events import ActuatorEvent, StepTrace, WorkflowRunResult
from geefox_actuator.models.ir import GFlowNode, GFlowWorkflow
from geefox_actuator.node_packages import InstalledCustomNode, NodePackage, NodeRegistry, TYPE, validate_output, validate_value

EventCallback = Callable[[ActuatorEvent], Awaitable[None] | None]

_LINEAR_EXECUTORS = {
    "flow.start": exec_flow_start,
    "page.navigate": exec_page_navigate,
    "page.network_tap": exec_page_network_tap,
    "page.emulate": exec_page_emulate,
    "page.storage": exec_page_storage,
    "interact.click": exec_interact_click,
    "interact.input": exec_interact_input,
    "interact.form": exec_interact_form,
    "interact.scroll_mouse": exec_interact_scroll_mouse,
    "interact.dom_patch": exec_interact_dom_patch,
    "interact.focus": exec_interact_focus,
    "interact.keyboard": exec_interact_keyboard,
    "interact.pointer": exec_interact_pointer,
    "wait.until": exec_wait_until,
    "wait.assert": exec_wait_assert,
    "extract.structured": exec_extract_structured,
    "extract.scalar": exec_extract_scalar,
    "extract.api_tap": exec_extract_api_tap,
    "extract.media": exec_extract_media,
    "extract.element_info": exec_extract_element_info,
    "extract.table": exec_extract_table,
    "data.transform": exec_data_transform,
    "data.text_parse": exec_data_text_parse,
    "data.batch": exec_data_batch,
    "doc.parse": exec_doc_parse,
    "code.script": exec_code_script,
}

_MANAGER_EXECUTORS = {
    "net.http_request": exec_net_http_request,
    "net.proxy": exec_net_proxy,
    "net.notify": exec_net_notify,
    "io.cache": exec_io_cache,
    "ai.llm": exec_ai_llm,
    "doc.ocr": exec_doc_ocr,
    "product.extract_and_group": exec_product_extract_and_group,
    "io.file": exec_io_file,
    "io.database": exec_io_database,
    "system.shell": exec_system_shell,
    "cloak.identity_switch": exec_cloak_identity_switch,
    "cloak.fingerprint_probe": exec_cloak_fingerprint_probe,
    "cloak.human_action": exec_cloak_human_action,
}

_REPLAY_EXCLUDED = {
    "flow.start", "page.network_tap", "extract.media", "code.script",
    "control.human_checkpoint", "system.shell", "net.notify", "net.proxy", "cloak.identity_switch",
}
_READ_ONLY_REPLAY = {
    "extract.scalar", "extract.element_info", "extract.structured", "extract.table",
    "data.transform", "data.text_parse", "data.batch", "doc.parse", "cloak.fingerprint_probe",
}
_BROWSER_MUTATIONS = {
    "flow.start", "page.navigate", "page.emulate", "page.network_tap", "page.storage",
    "code.script", "control.loop", "net.proxy", "cloak.identity_switch", "cloak.human_action",
}


_DEFAULT_POLICY_TIMEOUT_MS = 30000


def _supports_replay(node_type: str) -> bool:
    return node_type == "page.tab_scope" or (
        (node_type in _LINEAR_EXECUTORS or node_type in _MANAGER_EXECUTORS)
        and node_type not in _REPLAY_EXCLUDED
    )


class ActuatorRunner:
    """Executes GFlow workflows on a Playwright BrowserSession."""

    def __init__(
        self,
        headless: bool = True,
        artifact_dir: str = "artifacts",
        on_event: EventCallback | None = None,
        capture_step_frames: bool = False,
        capture_step_screenshots: bool | None = None,
        max_iterations_cap: int | None = None,
        capture_step_inputs: bool = False,
        preview_limit: int | None = None,
        node_packages: dict[str, NodePackage] | None = None,
        node_manager: Any = None,
        human_checkpoints: dict[str, tuple[asyncio.Event, dict[str, Any]]] | None = None,
        auto_skip_human_checkpoint: bool = False,
        allow_output_delivery: bool = True,
        dry_run: bool | None = None,
        emit_context: OutputEmitContext | None = None,
        proxy_context: Any = None,
    ) -> None:
        self.headless = headless
        self.artifact_dir = artifact_dir
        self.on_event = on_event
        self.capture_step_frames = capture_step_frames
        self.capture_step_screenshots = (
            capture_step_frames if capture_step_screenshots is None else capture_step_screenshots
        )
        self.max_iterations_cap = max_iterations_cap
        self.capture_step_inputs = capture_step_inputs
        self.preview_limit = preview_limit
        self.restricted_replay = False
        self.node_packages = (node_packages if node_packages is not None
                              else NodeRegistry(Path(artifact_dir) / "node-packages").packages)
        self.node_manager = node_manager
        self.human_checkpoints = human_checkpoints
        self.auto_skip_human_checkpoint = auto_skip_human_checkpoint
        self.dry_run = (not allow_output_delivery) if dry_run is None else bool(dry_run)
        self.allow_output_delivery = False if self.dry_run else allow_output_delivery
        self.emit_context = emit_context
        self.proxy_context = proxy_context
        self.checkpoints: dict[str, StepCheckpoint] = {}
        self.step_history: StepHistory | None = None
        self._step_target: str | None = None
        self._step_path: set[str] | None = None
        self._step_containers: set[str | None] = set()
        self._stop_requested = False
        self._datasets_lock = asyncio.Lock()
        self._human_checkpoint_lock = asyncio.Lock()
        self._artifacts_lock = asyncio.Lock()
        self._active_swarm_tasks: set[asyncio.Task[Any]] = set()

    def _compile(self, workflow: GFlowWorkflow) -> CompiledWorkflow:
        for node in workflow.nodes:
            if not node.disabled and TYPE.fullmatch(node.type):
                package = NodeRegistry.resolve(node.type, self.node_packages)
                if node.packageDigest and node.packageDigest != package.digest:
                    raise ValueError(f"节点「{node.label}」需要重新安装原始版本 {node.type}。")
        return compile_workflow(workflow, set(self.node_packages))

    def _check_nodes_availability(
        self,
        compiled: CompiledWorkflow,
        target_ids: set[str] | None = None,
        provider_kind: str | None = None,
    ) -> None:
        if provider_kind is not None:
            ensure_cloak_engine(
                compiled.workflow,
                provider_kind,
                self.node_manager,
                target_ids=target_ids,
            )
        if self.node_manager is None:
            return
        custom_bundles = {
            pkg.bundle.bundle_key: pkg.bundle
            for pkg in self.node_packages.values()
            if isinstance(pkg, InstalledCustomNode)
        }
        if custom_bundles and hasattr(self.node_manager, "sync_custom_packages"):
            self.node_manager.sync_custom_packages(custom_bundles, self.node_packages)
        for node in compiled.workflow.nodes:
            if node.disabled:
                continue
            if target_ids is not None and node.id not in target_ids:
                continue
            pkg = self.node_packages.get(node.type)
            custom_spec = pkg.spec(available=True, preferred=False) if pkg else None
            avail = self.node_manager.node_availability(node.type, custom_spec=custom_spec)
            if not avail.get("usable", True):
                raise ValueError(f"节点「{node.label}」({node.type}) 当前不可用：{avail.get('reason') or '请在节点管理器中配置并启用。'}")

    async def _wait_if_paused(self) -> None:
        return None

    def _sync_cloak_humanize_default(self, session: BrowserSession) -> None:
        if (
            getattr(session.provider, "kind", "") == "cloakbrowser"
            and self.node_manager is not None
            and hasattr(self.node_manager, "is_package_enabled")
            and self.node_manager.is_package_enabled("builtin.cloakbrowser")
        ):
            try:
                settings = self.node_manager.get_cloak_settings()
                session.default_cloak_humanize_preset = str(
                    settings.get("defaultHumanizePreset") or "off"
                )
            except Exception:
                session.default_cloak_humanize_preset = None
        else:
            session.default_cloak_humanize_preset = None

    def request_stop(self) -> None:
        self._stop_requested = True
        for task in list(self._active_swarm_tasks):
            if not task.done():
                task.cancel()

    async def _emit(self, evt: ActuatorEvent) -> None:
        if self.on_event is None:
            return
        res = self.on_event(evt)
        if asyncio.iscoroutine(res):
            await res

    def _collect_dry_run_meta(self, traces: list[StepTrace]) -> dict[str, Any] | None:
        if not self.dry_run:
            return None
        unverified: list[dict[str, Any]] = []
        seen_unverified: set[str] = set()
        simulated: list[dict[str, Any]] = []
        seen_simulated: set[str] = set()

        def _walk(items: list[StepTrace]) -> None:
            for tr in items:
                if tr.nodeType == "code.script":
                    if tr.nodeId not in seen_unverified:
                        seen_unverified.add(tr.nodeId)
                        unverified.append({
                            "nodeId": tr.nodeId,
                            "slug": tr.slug,
                            "nodeType": tr.nodeType,
                            "label": tr.label,
                            "reason": "Arbitrary user script code in code.script cannot be statically guaranteed side-effect-free during dry-run.",
                        })
                else:
                    pkg = self.node_packages.get(tr.nodeType)
                    if pkg is not None and getattr(pkg, "implementation", None) == "python_handler":
                        if tr.nodeId not in seen_unverified:
                            seen_unverified.add(tr.nodeId)
                            unverified.append({
                                "nodeId": tr.nodeId,
                                "slug": tr.slug,
                                "nodeType": tr.nodeType,
                                "label": tr.label,
                                "reason": "Custom Python handler code cannot be statically guaranteed side-effect-free during dry-run.",
                            })
                if isinstance(tr.output, dict) and tr.output.get("dryRunSimulated") is True:
                    if tr.nodeId not in seen_simulated:
                        seen_simulated.add(tr.nodeId)
                        simulated.append({
                            "nodeId": tr.nodeId,
                            "slug": tr.slug,
                            "nodeType": tr.nodeType,
                            "blockedSideEffect": tr.output.get("blockedSideEffect") or tr.output.get("dryRunIsolatedBackend") or "simulated",
                        })
                if tr.children:
                    _walk(tr.children)

        _walk(traces)
        return {
            "dryRun": True,
            "isolatedSinks": [
                "output.emit",
                "io.cache",
                "io.file(writes)",
                "io.database(writes)",
                "net.notify",
                "system.shell",
            ],
            "simulatedSideEffectNodes": simulated,
            "unverifiedSideEffectNodes": unverified,
        }

    async def run(
        self,
        workflow_raw: GFlowWorkflow | dict[str, Any],
        inputs: dict[str, Any] | None = None,
        session: BrowserSession | None = None,
    ) -> WorkflowRunResult:
        workflow = (
            workflow_raw
            if isinstance(workflow_raw, GFlowWorkflow)
            else GFlowWorkflow.model_validate(workflow_raw)
        )
        self.checkpoints.clear()
        run_id = f"run_{uuid.uuid4().hex[:10]}"
        owns_session = session is None
        needs_browser = workflow_requires_browser(workflow)
        if session is not None:
            active_session = session
        elif needs_browser:
            active_session = BrowserSession(headless=self.headless, artifact_dir=self.artifact_dir)
        else:
            active_session = BrowserSession(
                provider=NoBrowserProvider(),
                headless=self.headless,
                artifact_dir=self.artifact_dir,
            )

        state_store = StateStore(workflow.stateSchema)
        effective_dry_run = bool(self.dry_run or not self.allow_output_delivery)
        root_scope = ExecutionScope(
            inputs=inputs,
            input_schema=workflow.inputs,
            state_store=state_store,
            local_bindings={
                "$workflow": {"id": workflow.id, "name": workflow.name},
                "$dryRun": effective_dry_run,
                "$runId": run_id,
            },
            dry_run=effective_dry_run,
        )
        traces: list[StepTrace] = []
        datasets: dict[str, list[Any]] = {}
        node_outputs: dict[str, Any] = {}
        run_succeeded = False
        t0 = time.perf_counter()
        if self.capture_step_frames:
            await active_session.start_preview(run_id)

        try:
            active_session.set_browser_disabled(False)
            self._sync_cloak_humanize_default(active_session)
            compiled = self._compile(workflow)
            self._check_nodes_availability(
                compiled,
                provider_kind=getattr(active_session.provider, "kind", ""),
            )
            override = getattr(self.proxy_context, "default_override", None) if self.proxy_context is not None else None
            if isinstance(override, dict) and override:
                from geefox_actuator.browser.proxy import ProxySpec

                if override.get("direct"):
                    await active_session.switch_proxy(None, apply_scope="all", preserve_state=False)
                else:
                    await active_session.switch_proxy(
                        ProxySpec.from_dict(override),
                        apply_scope="all",
                        preserve_state=False,
                    )
            await self._emit(ActuatorEvent(event="run.started", runId=run_id, sessionId=active_session.session_id))
            if not compiled.entry_node_id:
                raise ValueError("Workflow has no executable entry node.")

            async with active_session.temporary_pages():
                await self._exec_chain(
                    entry_ids=[compiled.entry_node_id],
                    compiled=compiled,
                    session=active_session,
                    scope=root_scope,
                    run_id=run_id,
                    traces=traces,
                    datasets=datasets,
                    node_outputs=node_outputs,
                )

            status = "stopped" if self._stop_requested else "completed"
            run_succeeded = status == "completed"
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            shot = await active_session.capture_viewport_base64() if self.capture_step_frames else None
            await self._emit(
                ActuatorEvent(
                    event="run.stopped" if self._stop_requested else "run.completed",
                    runId=run_id,
                    sessionId=active_session.session_id,
                    durationMs=duration_ms,
                    screenshotBase64=shot,
                )
            )
            return WorkflowRunResult(
                runId=run_id,
                workflowId=workflow.id,
                status=status,  # type: ignore[arg-type]
                durationMs=duration_ms,
                datasets=datasets,
                state=state_store.snapshot(),
                nodeOutputs=node_outputs,
                traces=traces,
                artifacts=active_session.artifacts.records,
                dryRunMeta=self._collect_dry_run_meta(traces),
            )
        except asyncio.CancelledError:
            if not self._stop_requested:
                raise
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            await self._emit(ActuatorEvent(
                event="run.stopped", runId=run_id, sessionId=active_session.session_id, durationMs=duration_ms,
            ))
            return WorkflowRunResult(
                runId=run_id, workflowId=workflow.id, status="stopped", durationMs=duration_ms,
                datasets=datasets, state=state_store.snapshot(), nodeOutputs=node_outputs,
                traces=traces, artifacts=active_session.artifacts.records,
                dryRunMeta=self._collect_dry_run_meta(traces),
            )
        except Exception as exc:
            duration_ms = round((time.perf_counter() - t0) * 1000, 1)
            await self._emit(
                ActuatorEvent(
                    event="run.failed",
                    runId=run_id,
                    sessionId=active_session.session_id,
                    durationMs=duration_ms,
                    error=str(exc),
                )
            )
            return WorkflowRunResult(
                runId=run_id,
                workflowId=workflow.id,
                status="failed",
                durationMs=duration_ms,
                datasets=datasets,
                state=state_store.snapshot(),
                nodeOutputs=node_outputs,
                traces=traces,
                artifacts=active_session.artifacts.records,
                error=str(exc),
                dryRunMeta=self._collect_dry_run_meta(traces),
            )
        finally:
            if run_succeeded and not effective_dry_run and self.emit_context and self.emit_context.attach_cache_refs:
                try:
                    backfill = state_store.collect_post_emit_cache_refs()
                    if backfill:
                        self.emit_context.attach_cache_refs(backfill)
                except Exception:
                    pass
            active_session.set_browser_disabled(False)
            active_session.clear_preview_source(run_id)
            for dry_path in getattr(state_store, "_dryrun_cache_files", ()):
                for suffix in ("", "-wal", "-shm"):
                    with suppress(OSError):
                        Path(f"{dry_path}{suffix}").unlink(missing_ok=True)
            for sandbox_dir in getattr(state_store, "_dryrun_sandbox_dirs", ()):
                with suppress(OSError):
                    shutil.rmtree(sandbox_dir, ignore_errors=True)
            if owns_session:
                await active_session.close()

    async def run_through_step(
        self, workflow: GFlowWorkflow, node_id: str, session: BrowserSession, history: StepHistory,
    ) -> tuple[StepTrace, list[StepTrace], bool]:
        compiled = self._compile(workflow)
        node = compiled.nodes_by_id.get(node_id)
        if not node or node.disabled:
            raise ValueError("该节点不存在或已停用。")
        self.step_history = history
        self._step_target = node_id
        self._step_path = step_path(compiled, node_id)
        self._step_containers = parent_scopes(compiled, node_id)
        self._check_nodes_availability(
            compiled,
            self._step_path,
            provider_kind=getattr(session.provider, "kind", ""),
        )
        self._sync_cloak_humanize_default(session)
        session.set_browser_disabled(False)
        page = session.current_page if session.is_started else None
        scope = ExecutionScope(
            inputs=history.inputs,
            input_schema=workflow.inputs,
            state_store=StateStore(workflow.stateSchema),
            local_bindings={"$workflow": {"id": workflow.id, "name": workflow.name}, "$dryRun": True},
            dry_run=True,
        )
        entries: list[str] = []
        reused = False
        for boundary in reversed(history.boundaries.values()):
            saved = boundary.checkpoint
            previous = compiled.nodes_by_id.get(saved.node_id)
            current_url = page.url if page else None
            if (saved.expired or saved.page is not page or saved.page_url != current_url
                or boundary.browser_revision != session.browser_revision
                or not previous or previous.id == node_id or previous.id not in self._step_path
                or previous.parentId not in self._step_containers):
                continue
            targets = list(dict.fromkeys(
                target for target in compiled.next_targets(previous.id, boundary.handle)
                if target in self._step_path and compiled.nodes_by_id[target].parentId == previous.parentId
            ))
            if len(targets) != 1:
                continue
            prefix = step_path(compiled, previous.id)
            required = step_path(compiled, targets[0], include_target_body=False) - {targets[0]}
            if required <= prefix and step_signature(compiled, prefix) == boundary.signature:
                scope = saved.scope.copy_for_replay()
                entries = targets
                reused = True
                break
        if not reused:
            entry = compiled.entry_node_id
            if entry and entry in self._step_path:
                entries = [entry]
            else:
                roots = [candidate for candidate in compiled.children_by_parent.get(None, [])
                         if candidate.id in self._step_path and not candidate.disabled
                         and not any(edge.source in self._step_path for edge in compiled.incoming.get(candidate.id, []))]
                entries = [candidate.id for candidate in sorted(roots, key=lambda value: (value.position.x, value.position.y))]

        traces: list[StepTrace] = []
        run_id = f"step_{uuid.uuid4().hex[:8]}"
        await session.start_preview(run_id)
        prev_allow_delivery = self.allow_output_delivery
        prev_dry_run = self.dry_run
        self.allow_output_delivery = False
        self.dry_run = True
        try:
            await self._exec_chain(entries, compiled, session, scope, run_id, traces, {}, {})
        except StepReached:
            pass
        except Exception as exc:
            if not any(trace.status == "error" for trace in traces):
                raise ValueError(str(exc)) from exc
        finally:
            self.allow_output_delivery = prev_allow_delivery
            self.dry_run = prev_dry_run
            for dry_path in getattr(scope.state_store, "_dryrun_cache_files", ()):
                for suffix in ("", "-wal", "-shm"):
                    with suppress(OSError):
                        Path(f"{dry_path}{suffix}").unlink(missing_ok=True)
            for sandbox_dir in getattr(scope.state_store, "_dryrun_sandbox_dirs", ()):
                with suppress(OSError):
                    shutil.rmtree(sandbox_dir, ignore_errors=True)
            session.set_browser_disabled(False)
            session.clear_preview_source(run_id)

        target = next((trace for trace in reversed(traces) if trace.nodeId == node_id), None)
        if target is None:
            blocked = next((trace for trace in reversed(traces) if trace.status == "error"), None)
            error = (f"前置节点「{blocked.label}」执行失败：{blocked.error}" if blocked
                     else "未执行到此节点。请检查连线、分支条件或循环输入。")
            target = StepTrace(nodeId=node.id, slug=node.slug, nodeType=node.type, label=node.label,
                               status="error", durationMs=0, error=error,
                               pageUrl=session.current_page.url if session.is_started else None)
            traces.append(target)
        return target, traces, reused

    def _remember_step_boundary(
        self, node: GFlowNode, handle: str, compiled: CompiledWorkflow, session: BrowserSession, scope: ExecutionScope,
    ) -> None:
        if self.step_history is None or (node.parentId and self._step_target is None):
            return
        try:
            page = session.current_page if session.is_started else None
            snapshot = scope.copy_for_replay()
        except (RuntimeError, TypeError, ValueError, RecursionError):
            return
        saved = StepCheckpoint(node.id, node.parentId, snapshot, page, page.url if page else None, time.monotonic())
        self.step_history.remember(
            StepBoundary(saved, step_signature(compiled, step_path(compiled, node.id)), handle, session.browser_revision)
        )

    async def run_single_step(
        self,
        workflow_raw: GFlowWorkflow | dict[str, Any],
        node_id: str,
        session: BrowserSession,
        inputs: dict[str, Any] | None = None,
        prior_outputs: dict[str, Any] | None = None,
        replay_scope: ExecutionScope | None = None,
    ) -> StepTrace:
        """Interactive single-node step execution on a live BrowserSession."""
        workflow = (
            workflow_raw
            if isinstance(workflow_raw, GFlowWorkflow)
            else GFlowWorkflow.model_validate(workflow_raw)
        )
        compiled = self._compile(workflow)
        node = compiled.nodes_by_id.get(node_id)
        if node is None:
            raise ValueError(f"Node '{node_id}' not found in workflow.")
        self._check_nodes_availability(
            compiled,
            {node_id},
            provider_kind=getattr(session.provider, "kind", ""),
        )
        self._sync_cloak_humanize_default(session)

        if replay_scope is None:
            scope = ExecutionScope(
                inputs=inputs,
                input_schema=workflow.inputs,
                state_store=StateStore(workflow.stateSchema),
                local_bindings={"$workflow": {"id": workflow.id, "name": workflow.name}, "$dryRun": True},
                dry_run=True,
            )
            for k, v in (prior_outputs or {}).items():
                scope.set_output(k, k, v)
        else:
            scope = replay_scope.copy_for_replay()
            scope.dry_run = True

        traces: list[StepTrace] = []
        datasets: dict[str, list[Any]] = {}
        node_outputs: dict[str, Any] = {}
        run_id = f"step_{uuid.uuid4().hex[:8]}"
        if self.capture_step_frames:
            await session.start_preview(run_id)
        prev_allow_delivery = self.allow_output_delivery
        prev_dry_run = self.dry_run
        self.allow_output_delivery = False
        self.dry_run = True
        try:
            await self._exec_node_with_policy(
                node=node,
                compiled=compiled,
                session=session,
                scope=scope,
                run_id=run_id,
                traces=traces,
                datasets=datasets,
                node_outputs=node_outputs,
                probe_tab_open=replay_scope is not None and node.type == "page.tab_scope",
            )
        except Exception:
            if not traces or traces[-1].nodeId != node_id or traces[-1].status != "error":
                raise
        finally:
            self.allow_output_delivery = prev_allow_delivery
            self.dry_run = prev_dry_run
            for dry_path in getattr(scope.state_store, "_dryrun_cache_files", ()):
                for suffix in ("", "-wal", "-shm"):
                    with suppress(OSError):
                        Path(f"{dry_path}{suffix}").unlink(missing_ok=True)
            for sandbox_dir in getattr(scope.state_store, "_dryrun_sandbox_dirs", ()):
                with suppress(OSError):
                    shutil.rmtree(sandbox_dir, ignore_errors=True)
            session.clear_preview_source(run_id)
        return traces[-1]

    async def replay_single_step(
        self,
        workflow: GFlowWorkflow,
        node_id: str,
        session: BrowserSession,
        checkpoint: StepCheckpoint,
    ) -> tuple[StepTrace, str]:
        prev_allow_delivery = self.allow_output_delivery
        prev_dry_run = self.dry_run
        self.allow_output_delivery = False
        self.dry_run = True
        try:
            return await self._replay_single_step_inner(workflow, node_id, session, checkpoint)
        finally:
            self.allow_output_delivery = prev_allow_delivery
            self.dry_run = prev_dry_run

    async def _replay_single_step_inner(
        self,
        workflow: GFlowWorkflow,
        node_id: str,
        session: BrowserSession,
        checkpoint: StepCheckpoint,
    ) -> tuple[StepTrace, str]:
        if checkpoint.composite_path:
            return await self._replay_composite_step(workflow, node_id, session, checkpoint)
        node = next((entry for entry in workflow.nodes if entry.id == node_id), None)
        if checkpoint.expired or node_id != checkpoint.node_id or not node or node.disabled:
            raise StepReplayError("没有可用的步骤检查点，请重新试跑。")
        if node.parentId != checkpoint.parent_id:
            raise StepReplayError("节点作用域已变化，请重新试跑以建立新的上下文。")
        if not _supports_replay(node.type):
            raise StepReplayError(f"{node.type} 需要通过完整试跑验证。")

        if checkpoint.page is None and (not session.is_started or node.type == "page.tab_scope"):
            return await self.run_single_step(
                workflow, node_id, session, replay_scope=checkpoint.scope
            ), "live"

        live_page = await session.ensure_started()
        if checkpoint.page is live_page and not live_page.is_closed() and live_page.url == checkpoint.page_url:
            return await self.run_single_step(
                workflow, node_id, session, replay_scope=checkpoint.scope
            ), "live"
        if checkpoint.scope.loop_element is not None:
            raise StepReplayError("原 DOM 循环元素已不可用，请重新试跑以定位该元素。")
        if (
            not node.type.startswith(("extract.", "wait."))
            and node.type not in ("data.transform", "data.text_parse", "data.batch", "doc.parse", "net.http_request", "io.cache", "ai.llm", "doc.ocr", "io.file", "io.database")
        ):
            raise StepReplayError("原页面现场已失效，请重新建立页面后再试跑此步骤。")
        url = checkpoint.page_url
        if url and url != "about:blank" and not url.startswith(("http://", "https://", "file://")):
            raise StepReplayError("原页面无法从其地址重新打开，请重新试跑。")

        assert session.context is not None
        page = await session.context.new_page()
        session.push_page(page)
        try:
            if url and url != "about:blank":
                await page.goto(url, wait_until="domcontentloaded", timeout=10000)
            return await self.run_single_step(
                workflow, node_id, session, replay_scope=checkpoint.scope
            ), "reopened"
        finally:
            await session.pop_page()

    async def _replay_composite_step(
        self, workflow: GFlowWorkflow, node_id: str, session: BrowserSession, checkpoint: StepCheckpoint,
    ) -> tuple[StepTrace, str]:
        if checkpoint.expired or node_id != checkpoint.composite_path[0][0]:
            raise StepReplayError("封装节点的步骤检查点已失效，请重新试跑。")
        for owner_id, node_type, digest, parent_id, config in checkpoint.composite_path:
            owner = next((entry for entry in workflow.nodes if entry.id == owner_id), None)
            package = self.node_packages.get(node_type)
            if (not owner or owner.disabled or owner.type != node_type or owner.parentId != parent_id
                or owner.config != config or not package or package.digest != digest):
                raise StepReplayError("封装节点版本、配置或作用域已变化，请重新试跑。")
            try:
                self._compile(workflow)
            except ValueError as exc:
                raise StepReplayError(str(exc)) from exc
            workflow = package.graph
        try:
            current = session.current_page if session.is_started else None
        except RuntimeError:
            current = None
        if checkpoint.page is None:
            if current is not None or session.browser_revision != checkpoint.browser_revision:
                raise StepReplayError("内部步骤的浏览器现场已变化，请重新试跑封装节点。")
        elif (
            checkpoint.page.is_closed()
            or current is not checkpoint.page
            or session.page_version != checkpoint.page_version
            or session.browser_revision != checkpoint.browser_revision
        ):
            raise StepReplayError("内部步骤的浏览器现场已变化，请重新试跑封装节点。")
        target = next((entry for entry in workflow.nodes if entry.id == checkpoint.node_id), None)
        if not target or target.type not in _READ_ONLY_REPLAY:
            raise StepReplayError("此内部步骤需要重新运行封装节点。")
        self.on_event = None
        return await self.run_single_step(workflow, target.id, session, replay_scope=checkpoint.scope), "live"

    async def _exec_chain(
        self,
        entry_ids: list[str],
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
    ) -> None:
        visited_in_chain: set[str] = set()
        queue = list(entry_ids)

        while queue and not self._stop_requested:
            nid = queue.pop(0)
            if nid in visited_in_chain:
                continue
            visited_in_chain.add(nid)

            node = compiled.nodes_by_id.get(nid)
            if node is None or node.disabled:
                continue
            if self._step_path is not None and nid not in self._step_path:
                continue
            next_handle = await self._exec_node_with_policy(
                node=node,
                compiled=compiled,
                session=session,
                scope=scope,
                run_id=run_id,
                traces=traces,
                datasets=datasets,
                node_outputs=node_outputs,
            )
            if next_handle is not None and traces[-1].nodeId == nid and traces[-1].status == "success":
                self._remember_step_boundary(node, next_handle, compiled, session, scope)
            if nid == self._step_target:
                raise StepReached
            if next_handle is None:
                continue
            for nxt in compiled.next_targets(nid, next_handle):
                if nxt not in visited_in_chain:
                    queue.append(nxt)

    async def _exec_node_with_policy(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
        probe_tab_open: bool = False,
    ) -> str | None:
        if node.type in _BROWSER_MUTATIONS or node.type.startswith("interact."):
            session.browser_revision += 1
        if node.policy.jitterDelayMs and len(node.policy.jitterDelayMs) == 2:
            lo, hi = node.policy.jitterDelayMs
            if hi > 0:
                await asyncio.sleep(random.randint(max(0, lo), max(lo, hi)) / 1000.0)

        if self.capture_step_frames:
            session.mark_preview_source(run_id)
        await self._emit(
            ActuatorEvent(
                event="node.started",
                runId=run_id,
                sessionId=session.session_id,
                nodeId=node.id,
                slug=node.slug,
                nodeType=node.type,
                label=node.label,
            )
        )

        t0 = time.perf_counter()
        attempts = max(1, node.policy.retryCount + 1)
        last_err: Exception | None = None
        input_preview = None
        checkpoint = None
        children: list[StepTrace] = []
        package = self.node_packages.get(node.type)
        if package and getattr(package, "implementation", "composite") == "composite":
            attempts = 1

        for attempt in range(attempts):
            if self.capture_step_inputs:
                try:
                    original_page = session.current_page
                except RuntimeError:
                    original_page = None
                input_preview = inspect_step_inputs(node, scope, original_page, package.spec(available=True, preferred=False) if package else None)
                if _supports_replay(node.type) and (not self.restricted_replay or node.type in _READ_ONLY_REPLAY):
                    try:
                        replay_scope = scope.copy_for_replay()
                    except (TypeError, ValueError, RecursionError):
                        checkpoint = None
                    else:
                        checkpoint = StepCheckpoint(
                            node.id, node.parentId, replay_scope, original_page, input_preview["pageBefore"], time.monotonic(),
                            page_version=session.page_version if original_page else None, browser_revision=session.browser_revision,
                        )
            before_dispatch = len(traces)
            step_logs: list[str] = []
            try:
                output, next_handle = await self._dispatch_node(
                    node=node,
                    compiled=compiled,
                    session=session,
                    scope=scope,
                    run_id=run_id,
                    traces=traces,
                    datasets=datasets,
                    node_outputs=node_outputs,
                    probe_tab_open=probe_tab_open,
                    child_traces=children,
                    step_logs=step_logs,
                )
                duration_ms = round((time.perf_counter() - t0) * 1000, 1)
                scope.set_output(node.slug, node.id, output)
                node_outputs[node.slug] = output

                page_url = None
                try:
                    page_url = session.current_page.url
                except Exception:
                    pass

                trace = StepTrace(
                    nodeId=node.id,
                    slug=node.slug,
                    nodeType=node.type,
                    label=node.label,
                    status="success",
                    durationMs=duration_ms,
                    output=output,
                    pageUrl=page_url,
                    iteration=input_preview["iteration"] if input_preview else None,
                    inputPreview=input_preview,
                    diagnostics={"logs": step_logs} if step_logs else None,
                    children=children if children else None,
                )
                traces.append(trace)

                shot = await session.capture_viewport_base64() if self.capture_step_screenshots else None
                if shot:
                    try:
                        trace.screenshotArtifact = session.artifacts.save_bytes(
                            base64.b64decode(shot), f"{run_id}_{node.slug}.jpg", "image/jpeg"
                        )
                    except OSError:
                        pass
                await self._emit(
                    ActuatorEvent(
                        event="node.completed",
                        runId=run_id,
                        sessionId=session.session_id,
                        nodeId=node.id,
                        slug=node.slug,
                        nodeType=node.type,
                        label=node.label,
                        durationMs=duration_ms,
                        output=output,
                        pageUrl=page_url,
                        screenshotBase64=shot,
                    )
                )
                return next_handle
            except StepReached:
                await self._emit(ActuatorEvent(
                    event="node.paused", runId=run_id, sessionId=session.session_id,
                    nodeId=node.id, slug=node.slug, nodeType=node.type, label=node.label,
                ))
                raise
            except (LoopBreakSignal, LoopContinueSignal):
                raise
            except Exception as exc:
                last_err = exc
                if node.type in ("page.tab_scope", "cloak.profile_scope", "cloak.swarm_pool") and len(traces) > before_dispatch:
                    checkpoint = None  # The child trace identifies the failed step.
                if attempt < attempts - 1:
                    await asyncio.sleep(node.policy.retryBackoffMs / 1000.0)

        assert last_err is not None
        duration_ms = round((time.perf_counter() - t0) * 1000, 1)
        loop_context = scope.to_eval_dict().get("$loop")
        diagnostics = {}
        if isinstance(loop_context, dict):
            loop_item = loop_context.get("item")
            diagnostics["loopItemType"] = type(loop_item).__name__
            if isinstance(loop_item, dict):
                diagnostics["loopItemKeys"] = list(loop_item)[:20]
        try:
            failure_page = session.current_page.url
        except RuntimeError:
            failure_page = None
        trace_context = {
            "pageUrl": failure_page,
            "iteration": loop_context.get("index") if isinstance(loop_context, dict) else None,
            "diagnostics": diagnostics or None,
            "inputPreview": input_preview,
            "children": children if children else None,
        }
        failure_shot = await session.capture_viewport_base64() if self.capture_step_screenshots else None
        if failure_shot:
            try:
                trace_context["screenshotArtifact"] = session.artifacts.save_bytes(
                    base64.b64decode(failure_shot), f"{run_id}_{node.slug}_failed.jpg", "image/jpeg",
                )
            except OSError:
                pass
        if checkpoint is not None:
            checkpoint_id = uuid.uuid4().hex
            self.checkpoints[checkpoint_id] = checkpoint
            if len(self.checkpoints) > 8:
                self.checkpoints.pop(next(iter(self.checkpoints)))
            trace_context["checkpointId"] = checkpoint_id

        if node.policy.onError in ("continue_with_null", "fallback_value"):
            fb = None if node.policy.onError == "continue_with_null" else node.policy.fallbackValue
            scope.set_output(node.slug, node.id, fb)
            node_outputs[node.slug] = fb
            traces.append(
                StepTrace(
                    nodeId=node.id,
                    slug=node.slug,
                    nodeType=node.type,
                    label=node.label,
                    status="skipped",
                    durationMs=duration_ms,
                    output=fb,
                    error=str(last_err),
                    **trace_context,
                )
            )
            await self._emit(
                ActuatorEvent(
                    event="node.skipped",
                    runId=run_id,
                    sessionId=session.session_id,
                    nodeId=node.id,
                    slug=node.slug,
                    nodeType=node.type,
                    error=str(last_err),
                )
            )
            return "out"

        traces.append(
            StepTrace(
                nodeId=node.id,
                slug=node.slug,
                nodeType=node.type,
                label=node.label,
                status="error",
                durationMs=duration_ms,
                error=str(last_err),
                **trace_context,
            )
        )
        await self._emit(
            ActuatorEvent(
                event="node.failed",
                runId=run_id,
                sessionId=session.session_id,
                nodeId=node.id,
                slug=node.slug,
                nodeType=node.type,
                label=node.label,
                durationMs=duration_ms,
                error=str(last_err),
                screenshotBase64=failure_shot,
            )
        )
        raise last_err

    def _resolve_effective_node_timeout_ms(self, node: GFlowNode, *, always_enforce: bool = False) -> int:
        timeout_ms = int(getattr(node.policy, "timeoutMs", 0) or 0)
        if timeout_ms <= 0:
            return 0
        if always_enforce or node.type == "code.script":
            return timeout_ms
        # Ordinary long-running nodes (ai.llm, product.extract_and_group, io.database, wait.until, etc.)
        # carry the serialized IR default timeoutMs=30000 on every saved workflow.
        # Only apply a hard asyncio.timeout cutoff when timeoutMs was explicitly configured
        # to a non-default value (or policy.enforceTimeout is explicitly True).
        if getattr(node.policy, "enforceTimeout", False) is True:
            return timeout_ms
        fields_set = getattr(node.policy, "model_fields_set", set()) or set()
        if "timeoutMs" not in fields_set:
            return 0
        if timeout_ms == _DEFAULT_POLICY_TIMEOUT_MS:
            return 0
        return timeout_ms

    async def _run_with_node_timeout(
        self,
        node: GFlowNode,
        coro: Awaitable[Any],
        *,
        always_enforce: bool = False,
    ) -> Any:
        timeout_ms = self._resolve_effective_node_timeout_ms(node, always_enforce=always_enforce)
        if timeout_ms <= 0:
            return await coro
        try:
            async with asyncio.timeout(timeout_ms / 1000.0):
                return await coro
        except TimeoutError:
            raise TimeoutError(
                f"节点「{node.label}」({node.type}) 执行超时（超过 {timeout_ms}ms）。"
            ) from None

    async def _dispatch_node(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
        probe_tab_open: bool = False,
        child_traces: list[StepTrace] | None = None,
        step_logs: list[str] | None = None,
    ) -> tuple[Any, str | None]:
        nt = node.type
        if package := self.node_packages.get(nt):
            impl = getattr(package, "implementation", "composite")
            if impl == "http_template" and isinstance(package, InstalledCustomNode):
                return await self._run_with_node_timeout(
                    node,
                    exec_http_template_node(node, package, session, scope, node_manager=self.node_manager),
                ), "out"
            if impl == "python_handler" and isinstance(package, InstalledCustomNode):
                out, logs = await self._run_with_node_timeout(
                    node,
                    exec_python_handler_node(node, package, session, scope, node_manager=self.node_manager),
                    always_enforce=True,
                )
                if step_logs is not None and logs:
                    step_logs.extend(logs)
                return out, "out"
            return await self._exec_composite(node, package, session, scope, run_id,
                                              child_traces if child_traces is not None else []), "out"
        if nt == "extract.structured" and self.preview_limit is not None:
            return await self._run_with_node_timeout(
                node,
                exec_extract_structured(node, session, scope, preview_limit=self.preview_limit),
            ), "out"
        if nt == "flow.start":
            return await self._run_with_node_timeout(
                node,
                exec_flow_start(node, session, scope, proxy_context=self.proxy_context),
            ), "out"
        if nt in ("net.http_request", "net.proxy", "cloak.identity_switch", "cloak.fingerprint_probe", "cloak.human_action"):
            mgr_executor = _MANAGER_EXECUTORS[nt]
            return await self._run_with_node_timeout(
                node,
                mgr_executor(
                    node,
                    session,
                    scope,
                    node_manager=self.node_manager,
                    proxy_context=self.proxy_context,
                ),
            ), "out"
        executor = _LINEAR_EXECUTORS.get(nt)
        if executor:
            return await self._run_with_node_timeout(node, executor(node, session, scope)), "out"
        mgr_executor = _MANAGER_EXECUTORS.get(nt)
        if mgr_executor:
            return await self._run_with_node_timeout(
                node,
                mgr_executor(node, session, scope, node_manager=self.node_manager),
            ), "out"
        if nt == "control.human_checkpoint":
            return await self._exec_human_checkpoint(node, session, scope, run_id), "out"
        if nt == "page.tab_scope":
            return await self._exec_tab_scope(
                node, compiled, session, scope, run_id, traces, datasets, node_outputs, probe_tab_open,
            ), "out"
        if nt == "cloak.profile_scope":
            return await self._exec_cloak_profile_scope(
                node, compiled, session, scope, run_id, traces, datasets, node_outputs,
            ), "out"
        if nt == "cloak.swarm_pool":
            return await self._exec_cloak_swarm_pool(
                node,
                compiled,
                session,
                scope,
                run_id,
                traces,
                datasets,
                node_outputs,
                child_traces=child_traces,
            ), "out"
        if nt == "control.branch":
            matched, handle = eval_branch_condition(node, scope)
            return {"matched": matched, "branch": handle}, handle
        if nt == "control.loop_exit":
            try:
                trigger_loop_exit(node, scope)
            except (LoopBreakSignal, LoopContinueSignal) as signal:
                if node.id != self._step_target:
                    raise
                return {"action": "break" if isinstance(signal, LoopBreakSignal) else "continue",
                        "reason": signal.reason}, None
            return {}, None
        if nt == "control.loop":
            res = await self._exec_loop(node, compiled, session, scope, run_id, traces, datasets, node_outputs)
            return res, "out"
        if nt == "control.try_catch":
            res = await self._exec_try_catch(node, compiled, session, scope, run_id, traces, datasets, node_outputs)
            return res, "out"
        if nt == "output.emit":
            async with self._datasets_lock:
                out = await exec_output_emit(
                    node,
                    session,
                    scope,
                    datasets,
                    preview_limit=self.preview_limit,
                    allow_output_delivery=self.allow_output_delivery and self._step_target is None,
                    emit_context=self.emit_context,
                    run_id=run_id,
                )
            await self._emit(
                ActuatorEvent(
                    event="item.emitted",
                    runId=run_id,
                    sessionId=session.session_id,
                    nodeId=node.id,
                    slug=node.slug,
                    output=out,
                )
            )
            return out, "out"

        raise ValueError(f"Unsupported node type: '{nt}'")

    async def _exec_human_checkpoint(
        self,
        node: GFlowNode,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
    ) -> dict[str, Any]:
        cfg = node.config
        title = str(resolve_value(cfg.get("title", "等待人工完成操作"), scope) or "等待人工完成操作")
        instructions = str(resolve_value(cfg.get("instructions", ""), scope) or "")
        open_browser_view = bool(resolve_value(cfg.get("openBrowserView", True), scope))
        timeout_seconds = max(5, int(resolve_value(cfg.get("timeoutSeconds", 300), scope) or 300))
        raw_fields = resolve_value(cfg.get("inputFields", []), scope)
        if isinstance(raw_fields, str) and raw_fields.strip():
            raw_fields = json.loads(raw_fields)
        fields_list = [f for f in (raw_fields if isinstance(raw_fields, list) else []) if isinstance(f, dict)]

        if self.auto_skip_human_checkpoint or self.human_checkpoints is None:
            defaults = {
                str(f["key"]): f.get("default", "")
                for f in fields_list
                if f.get("key")
            }
            return {"resumed": True, "userInputs": defaults, "waitedMs": 0.0, "timedOut": False}

        async with self._human_checkpoint_lock:
            parent_preview = getattr(session, "_parent_preview_session", None)
            prev_preview = (
                parent_preview.override_preview_source(run_id, session)
                if parent_preview is not None
                else None
            )
            checkpoint_id = f"hcp_{uuid.uuid4().hex[:10]}"
            wait_event = asyncio.Event()
            result_box: dict[str, Any] = {}
            session.awaiting_human = True
            t0 = time.perf_counter()
            try:
                self.human_checkpoints[checkpoint_id] = (wait_event, result_box)
                page_url = session.current_page.url if session.is_started else None
                shot = await session.capture_viewport_base64() if self.capture_step_frames else None
                await self._emit(
                    ActuatorEvent(
                        event="node.waiting_human",
                        runId=run_id,
                        sessionId=session.session_id,
                        nodeId=node.id,
                        slug=node.slug,
                        nodeType=node.type,
                        label=node.label,
                        pageUrl=page_url,
                        screenshotBase64=shot,
                        checkpointPrompt={
                            "checkpointId": checkpoint_id,
                            "nodeId": node.id,
                            "nodeLabel": node.label,
                            "pageUrl": page_url,
                            "title": title,
                            "instructions": instructions,
                            "openBrowserView": open_browser_view,
                            "inputFields": fields_list,
                            "timeoutSeconds": timeout_seconds,
                        },
                    )
                )

                try:
                    await asyncio.wait_for(wait_event.wait(), timeout=timeout_seconds)
                except TimeoutError:
                    raise ValueError(f"人工介入等待超时（超过 {timeout_seconds} 秒未响应）。") from None
            finally:
                self.human_checkpoints.pop(checkpoint_id, None)
                session.awaiting_human = False
                async with session.preview_lock:
                    pass
                if parent_preview is not None:
                    parent_preview.restore_preview_source(run_id, prev_preview)

            if result_box.get("action") == "cancel":
                raise ValueError("用户中止了当前人工介入节点，流程已停止。")

            waited_ms = round((time.perf_counter() - t0) * 1000, 1)
            await self._emit(
                ActuatorEvent(
                    event="node.resumed",
                    runId=run_id,
                    sessionId=session.session_id,
                    nodeId=node.id,
                    slug=node.slug,
                    nodeType=node.type,
                    label=node.label,
                )
            )
            return {
                "resumed": True,
                "userInputs": result_box.get("userInputs") or {},
                "waitedMs": waited_ms,
                "timedOut": False,
            }

    async def _exec_composite(
        self, node: GFlowNode, package: NodePackage, session: BrowserSession,
        scope: ExecutionScope, run_id: str, traces: list[StepTrace],
    ) -> dict[str, Any]:
        values = {}
        for param in package.node.params:
            value = resolve_value(node.config[param.key], scope) if param.key in node.config else param.default
            validate_value(value, param.kind, param.label, param.required)
            values[param.key] = value
        if package.node.requiresPage:
            try:
                page = session.current_page
            except RuntimeError:
                page = None
            if not page or page.url == "about:blank":
                raise ValueError(f"「{node.label}」需要先打开网页。")
        parent_values = scope.to_eval_dict()
        bindings = {key: parent_values[key] for key in ("$loop", "$tab") if key in parent_values}
        if isinstance(package, InstalledCustomNode) and package.config_schema_obj():
            cfg_vals = resolve_custom_profile(package, node.config, scope, self.node_manager)
            bindings["$config"] = cfg_vals
            bindings["config"] = cfg_vals
        local = ExecutionScope(inputs=values, state_store=StateStore(package.graph.stateSchema),
                               local_bindings=bindings, loop_element=scope.loop_element)
        child = ActuatorRunner(
            artifact_dir=self.artifact_dir, capture_step_inputs=True,
            max_iterations_cap=self.max_iterations_cap, preview_limit=self.preview_limit,
            node_packages=self.node_packages, node_manager=self.node_manager,
            human_checkpoints=self.human_checkpoints, auto_skip_human_checkpoint=self.auto_skip_human_checkpoint,
        )
        child.restricted_replay = True
        compiled = child._compile(package.graph)
        async with asyncio.timeout(node.policy.timeoutMs / 1000):
            try:
                await child._exec_chain([package.node.entryId], compiled, session, local, run_id, traces, {}, {})
            except Exception as exc:
                failed = next((trace for trace in reversed(traces) if trace.status == "error"), None)
                raise ValueError(f"{failed.label} · {exc}" if failed else str(exc)) from exc
            finally:
                scope.state_store.merge_cache_writes(local.state_store.cache_writes)
                frame = (node.id, node.type, package.digest, node.parentId, node.config)
                for key, checkpoint in child.checkpoints.items():
                    checkpoint.composite_path = (frame, *checkpoint.composite_path)
                    self.checkpoints[key] = checkpoint
                while len(self.checkpoints) > 8:
                    self.checkpoints.pop(next(iter(self.checkpoints)))
        if not any(trace.nodeId == package.node.exitId and trace.status in ("success", "skipped") for trace in traces):
            raise ValueError("封装节点未到达声明的出口，请检查分支。")
        result = {}
        for output in package.node.outputs:
            value = resolve_value({"$kind": "ref", "path": output.path}, local)
            validate_output(value, output, output.name)
            result[output.name] = value
        return result

    async def _exec_tab_scope(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
        probe_tab_open: bool = False,
    ) -> dict[str, Any]:
        parent_page = await session.ensure_started()
        cfg = node.config
        mode = str(resolve_value(cfg.get("mode", "newTab"), scope) or "newTab")
        wait_until = str(resolve_value(cfg.get("waitUntil", "domcontentloaded"), scope) or "domcontentloaded")
        auto_close = bool(resolve_value(cfg.get("autoClose", True), scope))
        timeout = node.policy.timeoutMs

        target_url = ""
        if mode == "capturePopup":
            trig_spec = resolve_value(cfg.get("triggerLocator", {}), scope)
            loc, _ = await resolve_smart_locator(parent_page, trig_spec, loop_element=scope.loop_element)
            async with parent_page.expect_popup(timeout=timeout) as popup_info:
                await loc.click(timeout=timeout)
            new_page = await popup_info.value
        else:
            target_url = resolve_navigation_url(cfg.get("url", ""), scope, parent_page.url, allow_blank=True)
            assert session.context is not None
            new_page = await session.context.new_page()

        session.push_page(new_page)
        completed = False
        try:
            if mode == "capturePopup":
                await new_page.wait_for_load_state(wait_until, timeout=timeout)  # type: ignore[arg-type]
            elif target_url:
                await new_page.goto(target_url, wait_until=wait_until, timeout=timeout)  # type: ignore[arg-type]
            entry_ids = [] if probe_tab_open else compiled.container_entry_ids(node.id)
            if entry_ids:
                child_scope = scope.fork({"$tab": {"url": new_page.url}})
                await self._exec_chain(entry_ids, compiled, session, child_scope, run_id, traces, datasets, node_outputs)
            result = {
                "tabUrl": new_page.url if not new_page.is_closed() else "",
                "tabTitle": await new_page.title() if not new_page.is_closed() else "",
            }
            completed = True
            return result
        finally:
            await session.pop_page(close_tab=probe_tab_open or auto_close or not completed)

    async def _merge_child_artifacts(self, parent_session: BrowserSession, child_session: BrowserSession) -> None:
        records = list(child_session.artifacts.records)
        if not records:
            return
        async with self._artifacts_lock:
            existing_ids = {r.get("artifactId") for r in parent_session.artifacts.records if r.get("artifactId")}
            for rec in records:
                aid = rec.get("artifactId")
                if not aid or aid not in existing_ids:
                    parent_session.artifacts._records.append(rec)  # noqa: SLF001
                    if aid:
                        existing_ids.add(aid)

    async def _close_child_session_safely(
        self, parent_session: BrowserSession, child_session: BrowserSession
    ) -> None:
        close_task = asyncio.ensure_future(child_session.close())
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError:
            with suppress(BaseException):
                await close_task
            raise
        finally:
            await self._merge_child_artifacts(parent_session, child_session)

    @staticmethod
    async def _configure_child_proxy(
        child_session: BrowserSession,
        target_proxy_spec: ProxySpec | None,
        explicit_direct: bool,
    ) -> dict[str, Any]:
        child_session.active_http_proxy = target_proxy_spec
        child_session.active_browser_proxy = target_proxy_spec
        child_session.explicit_direct_proxy = explicit_direct
        start_opts: dict[str, Any] = {}
        if target_proxy_spec is not None:
            pw_proxy = await child_session.resolve_playwright_proxy(target_proxy_spec)
            if pw_proxy is not None:
                start_opts["proxy"] = pw_proxy
        elif explicit_direct:
            start_opts["proxy"] = None
        return start_opts

    async def _exec_cloak_profile_scope(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
    ) -> dict[str, Any]:
        assert_cloak_provider(session, node.label)
        cfg = node.config
        identity_mode = str(resolve_value(cfg.get("identityMode", "ephemeral_random"), scope) or "ephemeral_random").strip().lower()
        profile_name = str(resolve_value(cfg.get("profileName", ""), scope) or "").strip()
        seed_raw = resolve_value(cfg.get("seed", ""), scope)
        platform = str(resolve_value(cfg.get("platform", "inherit"), scope) or "inherit").strip().lower()
        geoip_mode = str(resolve_value(cfg.get("geoipMode", "auto"), scope) or "auto").strip().lower()
        webrtc_mode = normalize_webrtc_mode(resolve_value(cfg.get("webrtcMode", "align_proxy"), scope))
        viewport_mode = str(resolve_value(cfg.get("viewportMode", "inherit"), scope) or "inherit").strip().lower()
        proxy_mode = str(resolve_value(cfg.get("proxyMode", "inherit"), scope) or "inherit").strip().lower()
        proxy_profile_id = str(resolve_value(cfg.get("proxyProfileId", ""), scope) or "").strip() or None
        proxy_url = str(resolve_value(cfg.get("proxyUrl", ""), scope) or "").strip()
        initial_url_raw = cfg.get("initialUrl", "")
        wait_until = str(resolve_value(cfg.get("waitUntil", "domcontentloaded"), scope) or "domcontentloaded").strip()

        target_proxy_spec: ProxySpec | None = resolve_proxy_spec_from_context(
            mode=proxy_mode,
            profile_id=proxy_profile_id,
            custom_url=proxy_url,
            proxy_context=self.proxy_context,
            fallback_spec=session.active_browser_proxy,
        )

        fp_cfg: dict[str, Any] = {}
        if platform != "inherit":
            fp_cfg["platform"] = platform
        if geoip_mode != "inherit":
            fp_cfg["geoipMode"] = geoip_mode
        if webrtc_mode != "inherit":
            fp_cfg["webrtcMode"] = webrtc_mode
        if viewport_mode != "inherit":
            fp_cfg["viewportMode"] = viewport_mode

        user_data_dir: str | None = None
        force_ephemeral = True
        resolved_profile_name: str | None = None

        if identity_mode == "ephemeral_fixed":
            fp_cfg["seedMode"] = "fixed"
            fp_cfg["seed"] = _parse_optional_seed(seed_raw, "固定指纹种子")
        elif identity_mode == "vault_profile":
            if not profile_name:
                raise ValueError("「独立指纹档案作用域」选择持久命名档案模式时必须填写档案名称。")
            fp_cfg["seedMode"] = "profile_persistent"
            force_ephemeral = False
        else:
            identity_mode = "ephemeral_random"
            fp_cfg["seedMode"] = "random_per_run"

        async with AsyncExitStack() as stack:
            if identity_mode == "vault_profile":
                vault = resolve_cloak_vault(session, self.node_manager)
                vault_rec = await stack.enter_async_context(vault.lock_profile(profile_name))
                user_data_dir = str(vault_rec["path"])
                resolved_profile_name = str(vault_rec["name"])
                if platform == "inherit" and vault_rec.get("platform") in ("windows", "macos", "linux"):
                    fp_cfg["platform"] = vault_rec["platform"]

            child_provider = session.provider.spawn_isolated(
                fingerprint_config=fp_cfg,
                user_data_dir=user_data_dir,
                force_ephemeral=force_ephemeral,
                profile_name=resolved_profile_name,
            )
            child_session = BrowserSession(
                session_id=f"{session.session_id}__scope_{uuid.uuid4().hex[:6]}",
                provider=child_provider,
                headless=session.headless,
                artifact_dir=session.artifacts.root_dir,
            )
            child_session._parent_preview_session = session
            child_session.humanize_preset = session.humanize_preset
            child_session.default_cloak_humanize_preset = session.default_cloak_humanize_preset
            stack.push_async_callback(self._close_child_session_safely, session, child_session)

            explicit_direct = (proxy_mode == "direct") or (
                proxy_mode == "inherit" and session.explicit_direct_proxy
            )
            start_opts = await self._configure_child_proxy(child_session, target_proxy_spec, explicit_direct)

            page = await child_session.ensure_started(**start_opts)
            if initial_url_raw is not None and str(initial_url_raw).strip():
                nav_url = resolve_navigation_url(initial_url_raw, scope, page.url, allow_blank=True)
                if nav_url:
                    await page.goto(nav_url, wait_until=wait_until, timeout=node.policy.timeoutMs)  # type: ignore[arg-type]

            fp_info = dict(child_session.active_fingerprint or {})
            cloak_ctx = {
                **fp_info,
                "identityMode": identity_mode,
                "profileName": resolved_profile_name or fp_info.get("profileName") or "",
                "scopeNodeSlug": node.slug,
            }
            child_scope = scope.fork({"$cloak": cloak_ctx, "cloak": cloak_ctx})

            entry_ids = compiled.container_entry_ids(node.id)
            before_len = len(traces)
            if entry_ids:
                await self._exec_chain(
                    entry_ids, compiled, child_session, child_scope, run_id, traces, datasets, node_outputs
                )

            final_url = ""
            with suppress(Exception):
                if child_session.is_started and not child_session.current_page.is_closed():
                    final_url = child_session.current_page.url

            return {
                "identityMode": identity_mode,
                "profileName": resolved_profile_name or "",
                "seed": fp_info.get("seed"),
                "platform": fp_info.get("platform") or "",
                "timezone": fp_info.get("timezone") or "",
                "locale": fp_info.get("locale") or "",
                "webrtcIp": fp_info.get("webrtcIp") or "",
                "exitIp": fp_info.get("exitIp") or "",
                "finalUrl": final_url,
                "stepsExecuted": max(0, len(traces) - before_len),
            }

    async def _exec_cloak_swarm_pool(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
        child_traces: list[StepTrace] | None = None,
    ) -> dict[str, Any]:
        assert_cloak_provider(session, node.label)
        cfg = node.config
        dispatch_mode = str(resolve_value(cfg.get("dispatchMode", "worker_pool"), scope) or "worker_pool").strip().lower()
        if dispatch_mode not in ("worker_pool", "per_item", "multi_identity"):
            raise ValueError(f"不支持的并发调度模式：{dispatch_mode}")

        requested_concurrency = max(1, int(resolve_value(cfg.get("concurrency", 2), scope) or 2))
        max_items = max(1, int(resolve_value(cfg.get("maxItems", 50), scope) or 50))
        instance_count = max(1, min(16, int(resolve_value(cfg.get("instanceCount", 3), scope) or 3)))
        identity_strategy = str(resolve_value(cfg.get("identityStrategy", "ephemeral_random"), scope) or "ephemeral_random").strip().lower()
        if identity_strategy not in ("ephemeral_random", "vault_profiles", "seed_list"):
            raise ValueError(f"不支持的指纹身份分配策略：{identity_strategy}")

        profile_names = list(dict.fromkeys(parse_swarm_string_list(resolve_value(cfg.get("profileNames", ""), scope))))
        seed_list = parse_swarm_seeds(resolve_value(cfg.get("seeds", ""), scope)) if identity_strategy == "seed_list" else []
        platform_cfg = str(resolve_value(cfg.get("platform", "inherit"), scope) or "inherit").strip().lower()
        proxy_strategy = str(resolve_value(cfg.get("proxyStrategy", "inherit"), scope) or "inherit").strip().lower()
        proxy_group = str(resolve_value(cfg.get("proxyGroupName", ""), scope) or "").strip()
        proxy_list_raw = parse_swarm_string_list(resolve_value(cfg.get("proxyList", ""), scope))
        geoip_mode = str(resolve_value(cfg.get("geoipMode", "auto"), scope) or "auto").strip().lower()
        webrtc_mode = normalize_webrtc_mode(resolve_value(cfg.get("webrtcMode", "align_proxy"), scope))
        viewport_mode = str(resolve_value(cfg.get("viewportMode", "inherit"), scope) or "inherit").strip().lower()
        rotate_every = max(0, int(resolve_value(cfg.get("rotateIdentityEvery", 0), scope) or 0))
        retry_on_error = max(0, min(3, int(resolve_value(cfg.get("retryOnError", 0), scope) or 0)))
        fail_fast = bool(resolve_value(cfg.get("failFast", False), scope))
        collect_expr = str(cfg.get("collectFrom") or "").strip()

        is_step_debug = node.id in self._step_containers
        if dispatch_mode == "multi_identity":
            target_count = instance_count
            if self.max_iterations_cap is not None:
                target_count = min(target_count, max(1, self.max_iterations_cap))
            if self.preview_limit is not None:
                target_count = min(target_count, max(1, self.preview_limit))
            task_items: list[Any] = [{"instanceIndex": i} for i in range(max(0, target_count))]
        else:
            raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
            task_items = list(raw_items) if isinstance(raw_items, (list, tuple)) else ([] if raw_items is None else [raw_items])
            effective_limit = max_items
            if self.max_iterations_cap is not None:
                effective_limit = min(effective_limit, self.max_iterations_cap)
            if self.preview_limit is not None:
                effective_limit = min(effective_limit, max(1, self.preview_limit))
            task_items = task_items[:max(0, effective_limit)]

        if is_step_debug:
            task_items = task_items[:1]

        if not task_items:
            return {
                "dispatchMode": dispatch_mode,
                "concurrency": 0,
                "totalTasks": 0,
                "succeeded": 0,
                "failed": 0,
                "collected": [],
                "workers": [],
                "errors": [],
            }

        pkg_cap = resolve_swarm_concurrency_cap(self.node_manager)
        effective_concurrency = max(1, min(requested_concurrency, pkg_cap, 16, len(task_items)))
        if self.preview_limit is not None:
            effective_concurrency = min(effective_concurrency, 2)

        if identity_strategy == "vault_profiles":
            if not profile_names:
                raise ValueError("「多指纹并发执行池」选择命名指纹档案策略时，请至少填写 1 个档案名称。")
            if dispatch_mode == "worker_pool":
                effective_concurrency = min(effective_concurrency, len(profile_names))
        elif identity_strategy == "seed_list" and not seed_list:
            raise ValueError("「多指纹并发执行池」选择固定种子列表策略时，请至少填写 1 个有效种子 (10000-99999)。")

        if is_step_debug:
            effective_concurrency = 1

        pool_proxies: list[ProxySpec] = []
        if proxy_strategy == "rotate_pool":
            if self.proxy_context is None:
                raise ValueError("当前执行环境未注入代理管理器，无法按代理池分配多实例代理。")
            raw_proxies = self.proxy_context.list_enabled_profiles(proxy_group or None)
            pool_proxies = [ProxySpec.from_dict(p) for p in raw_proxies if isinstance(p, dict)]
            if not pool_proxies:
                raise ValueError(f"代理池中暂无可用启用代理（分组：{proxy_group or '全部'}）。")
        elif proxy_strategy == "custom_list":
            if not proxy_list_raw:
                raise ValueError("使用自定义代理列表策略时，请至少填写 1 条代理 URL。")
            pool_proxies = [parse_proxy_url(u, name=f"SwarmProxy#{idx + 1}") for idx, u in enumerate(proxy_list_raw)]

        entry_ids = compiled.container_entry_ids(node.id)
        abort_event = asyncio.Event()
        progress_lock = asyncio.Lock()
        completed_count = 0
        succeeded_count = 0
        failed_count = 0
        first_fatal_error: Exception | None = None
        collected_by_index: dict[int, list[Any]] = {}
        error_records: list[dict[str, Any]] = []
        worker_summaries: list[dict[str, Any]] = []
        group_traces: list[StepTrace] = []

        async def _open_worker_session(
            stack: AsyncExitStack,
            slot: int,
            seq_idx: int,
            *,
            exclude_seeds: set[int] | None = None,
        ) -> tuple[BrowserSession, dict[str, Any]]:
            fp_cfg: dict[str, Any] = {}
            plat = resolve_swarm_platform(platform_cfg, seq_idx)
            if plat:
                fp_cfg["platform"] = plat
            if geoip_mode != "inherit":
                fp_cfg["geoipMode"] = geoip_mode
            if webrtc_mode != "inherit":
                fp_cfg["webrtcMode"] = webrtc_mode
            if viewport_mode != "inherit":
                fp_cfg["viewportMode"] = viewport_mode

            user_data_dir: str | None = None
            resolved_profile_name: str | None = None
            force_ephemeral = True

            if identity_strategy == "vault_profiles":
                chosen_prof = profile_names[seq_idx % len(profile_names)]
                vault = resolve_cloak_vault(session, self.node_manager)
                vault_rec = await stack.enter_async_context(vault.lock_profile(chosen_prof))
                user_data_dir = str(vault_rec["path"])
                resolved_profile_name = str(vault_rec["name"])
                force_ephemeral = False
                fp_cfg["seedMode"] = "profile_persistent"
                if not plat and vault_rec.get("platform") in ("windows", "macos", "linux"):
                    fp_cfg["platform"] = vault_rec["platform"]
            elif identity_strategy == "seed_list":
                chosen_seed = seed_list[seq_idx % len(seed_list)]
                if exclude_seeds and len(seed_list) > 1 and chosen_seed in exclude_seeds:
                    for off in range(1, len(seed_list)):
                        alt = seed_list[(seq_idx + off) % len(seed_list)]
                        if alt not in exclude_seeds:
                            chosen_seed = alt
                            break
                fp_cfg["seedMode"] = "fixed"
                fp_cfg["seed"] = chosen_seed
            else:
                fp_cfg["seedMode"] = "random_per_run"

            if proxy_strategy == "direct":
                target_proxy: ProxySpec | None = None
                explicit_direct = True
            elif proxy_strategy in ("rotate_pool", "custom_list"):
                target_proxy = pool_proxies[seq_idx % len(pool_proxies)]
                explicit_direct = False
            else:
                target_proxy = session.active_browser_proxy
                explicit_direct = session.explicit_direct_proxy

            child_provider = session.provider.spawn_isolated(
                fingerprint_config=fp_cfg,
                user_data_dir=user_data_dir,
                force_ephemeral=force_ephemeral,
                profile_name=resolved_profile_name,
            )
            child_session = BrowserSession(
                session_id=f"{session.session_id}__swarm_{slot}_{uuid.uuid4().hex[:6]}",
                provider=child_provider,
                headless=session.headless,
                artifact_dir=session.artifacts.root_dir,
            )
            child_session._parent_preview_session = session
            child_session.humanize_preset = session.humanize_preset
            child_session.default_cloak_humanize_preset = session.default_cloak_humanize_preset
            if slot == 0:
                session.share_preview_with(child_session)
            stack.push_async_callback(self._close_child_session_safely, session, child_session)

            start_opts = await self._configure_child_proxy(child_session, target_proxy, explicit_direct)
            await child_session.ensure_started(**start_opts)
            fp_info = dict(child_session.active_fingerprint or {})
            meta = {
                "seed": fp_info.get("seed"),
                "platform": fp_info.get("platform") or plat or "",
                "profileName": resolved_profile_name or fp_info.get("profileName") or "",
                "proxyLabel": target_proxy.display_label if target_proxy else "direct",
                "exitIp": fp_info.get("exitIp") or (target_proxy.exit_ip or "" if target_proxy else ""),
                "countryCode": fp_info.get("countryCode") or (target_proxy.country_code or "" if target_proxy else ""),
                "timezone": fp_info.get("timezone") or "",
                "locale": fp_info.get("locale") or "",
                "webrtcIp": fp_info.get("webrtcIp") or "",
            }
            return child_session, meta

        async def _run_item_once(
            worker_sess: BrowserSession,
            identity_meta: dict[str, Any],
            *,
            slot: int,
            worker_id: str,
            item_idx: int,
            item: Any,
            attempt: int,
            target_traces: list[StepTrace],
        ) -> None:
            cloak_ctx = {
                **(worker_sess.active_fingerprint or {}),
                "identityMode": identity_strategy,
                "profileName": identity_meta.get("profileName", ""),
                "scopeNodeSlug": node.slug,
            }
            swarm_ctx = {
                "workerId": worker_id,
                "slot": slot,
                "index": item_idx,
                "itemIndex": item_idx,
                "attempt": attempt,
                "total": len(task_items),
                "item": item,
            }
            loop_ctx = {
                "item": item,
                "index": item_idx,
                "page": item_idx + 1,
                "isFirst": item_idx == 0,
                "isLast": item_idx == len(task_items) - 1,
            }
            child_scope = scope.fork(
                bindings={
                    "$cloak": cloak_ctx,
                    "cloak": cloak_ctx,
                    "$swarm": swarm_ctx,
                    "swarm": swarm_ctx,
                    "$loop": loop_ctx,
                    "loop": loop_ctx,
                    node.slug: loop_ctx,
                }
            )
            local_outputs: dict[str, Any] = {}
            try:
                if entry_ids:
                    await self._exec_chain(
                        entry_ids,
                        compiled,
                        worker_sess,
                        child_scope,
                        run_id,
                        target_traces,
                        datasets,
                        local_outputs,
                    )
            except (LoopBreakSignal, LoopContinueSignal):
                pass

            if collect_expr:
                val = evaluate_safe_expression(collect_expr, child_scope)
                if val is None and "{{" in collect_expr:
                    val = resolve_value(collect_expr, child_scope)
                unwrapped = _unwrap_items_if_envelope(val)
                if isinstance(unwrapped, list):
                    collected_by_index[item_idx] = list(unwrapped)
                elif unwrapped is not None:
                    collected_by_index[item_idx] = [unwrapped]

        async def _emit_progress(worker_sess: BrowserSession | None, slot: int, item_idx: int) -> None:
            nonlocal completed_count
            async with progress_lock:
                completed_count += 1
                idx_now = completed_count - 1
            await self._emit(
                ActuatorEvent(
                    event="loop.iteration",
                    runId=run_id,
                    sessionId=worker_sess.session_id if worker_sess is not None else session.session_id,
                    nodeId=node.id,
                    slug=node.slug,
                    output={"index": idx_now, "total": len(task_items), "slot": slot, "itemIndex": item_idx},
                )
            )

        def _trigger_abort(err: Exception) -> None:
            nonlocal first_fatal_error
            if fail_fast and first_fatal_error is None:
                first_fatal_error = err
                abort_event.set()
                cur_task = asyncio.current_task()
                for t in list(self._active_swarm_tasks):
                    if t is not cur_task and not t.done():
                        t.cancel()

        tasks: list[asyncio.Task[Any]] = []
        if dispatch_mode == "worker_pool":
            work_queue: asyncio.Queue[tuple[int, Any] | None] = asyncio.Queue()
            for idx, item in enumerate(task_items):
                work_queue.put_nowait((idx, item))
            for _ in range(effective_concurrency):
                work_queue.put_nowait(None)

            async def _worker_loop(slot: int) -> None:
                nonlocal succeeded_count, failed_count
                worker_id = f"worker_{slot + 1}"
                slot_t0 = time.perf_counter()
                slot_traces: list[StepTrace] = []
                slot_processed = 0
                slot_succeeded = 0
                slot_failed = 0
                last_err_msg: str | None = None
                last_meta: dict[str, Any] = {}
                rotation_epoch = 0
                session_processed = 0
                exclude_seeds: set[int] = set()

                async def _drain_sentinel() -> tuple[int, Any] | None:
                    return await work_queue.get()

                session_stack: AsyncExitStack | None = None
                worker_sess: BrowserSession | None = None
                identity_meta: dict[str, Any] = {}
                try:
                    while not self._stop_requested and not abort_event.is_set():
                        await self._wait_if_paused()
                        queued = await _drain_sentinel()
                        if queued is None:
                            break
                        item_idx, item = queued
                        attempt = 0
                        item_done = False
                        while not item_done and not self._stop_requested and not abort_event.is_set():
                            await self._wait_if_paused()
                            attempt += 1
                            target_traces = traces if is_step_debug else slot_traces
                            try:
                                if (
                                    worker_sess is None
                                    or (rotate_every > 0 and session_processed >= rotate_every)
                                ):
                                    if session_stack is not None:
                                        with suppress(BaseException):
                                            await session_stack.aclose()
                                        session_stack = None
                                        worker_sess = None
                                        identity_meta = {}
                                        session_processed = 0
                                        rotation_epoch += 1
                                    session_stack = AsyncExitStack()
                                    await session_stack.__aenter__()
                                    seq_idx = slot + rotation_epoch * effective_concurrency
                                    worker_sess, identity_meta = await _open_worker_session(
                                        session_stack, slot, seq_idx, exclude_seeds=exclude_seeds
                                    )
                                    last_meta = dict(identity_meta)
                                    if identity_meta.get("seed") is not None:
                                        exclude_seeds.add(int(identity_meta["seed"]))

                                assert worker_sess is not None
                                await _run_item_once(
                                    worker_sess,
                                    identity_meta,
                                    slot=slot,
                                    worker_id=worker_id,
                                    item_idx=item_idx,
                                    item=item,
                                    attempt=attempt,
                                    target_traces=target_traces,
                                )
                                slot_processed += 1
                                session_processed += 1
                                slot_succeeded += 1
                                async with progress_lock:
                                    succeeded_count += 1
                                await _emit_progress(worker_sess, slot, item_idx)
                                item_done = True
                            except (asyncio.CancelledError, StepReached):
                                raise
                            except Exception as exc:
                                last_err_msg = str(exc)
                                if attempt <= retry_on_error:
                                    if session_stack is not None:
                                        with suppress(BaseException):
                                            await session_stack.aclose()
                                        session_stack = None
                                        worker_sess = None
                                        identity_meta = {}
                                        session_processed = 0
                                        rotation_epoch += 1
                                    continue
                                if worker_sess is None and session_stack is not None:
                                    with suppress(BaseException):
                                        await session_stack.aclose()
                                    session_stack = None
                                    identity_meta = {}
                                    session_processed = 0
                                    rotation_epoch += 1
                                slot_processed += 1
                                if worker_sess is not None:
                                    session_processed += 1
                                slot_failed += 1
                                async with progress_lock:
                                    failed_count += 1
                                    error_records.append(
                                        {
                                            "index": item_idx,
                                            "workerId": worker_id,
                                            "slot": slot,
                                            "seed": identity_meta.get("seed"),
                                            "error": str(exc),
                                        }
                                    )
                                _trigger_abort(exc)
                                await _emit_progress(worker_sess, slot, item_idx)
                                item_done = True
                finally:
                    if session_stack is not None:
                        with suppress(BaseException):
                            await session_stack.aclose()
                    summary = {
                        "workerId": worker_id,
                        "slot": slot,
                        "seed": last_meta.get("seed"),
                        "platform": last_meta.get("platform", ""),
                        "profileName": last_meta.get("profileName", ""),
                        "proxyLabel": last_meta.get("proxyLabel", ""),
                        "exitIp": last_meta.get("exitIp", ""),
                        "countryCode": last_meta.get("countryCode", ""),
                        "tasksProcessed": slot_processed,
                        "succeeded": slot_succeeded,
                        "failed": slot_failed,
                    }
                    if slot_processed > 0 or not is_step_debug:
                        async with progress_lock:
                            worker_summaries.append(summary)
                            if not is_step_debug:
                                group_traces.append(
                                    StepTrace(
                                        nodeId=f"{node.id}__worker_{slot}",
                                        slug=f"{node.slug}_w{slot + 1}",
                                        nodeType="cloak.swarm_worker",
                                        label=f"Worker #{slot + 1}",
                                        status="error" if (slot_failed > 0 and slot_succeeded == 0) else "success",
                                        durationMs=round((time.perf_counter() - slot_t0) * 1000, 1),
                                        output=summary,
                                        error=last_err_msg if slot_failed > 0 else None,
                                        children=slot_traces or None,
                                        workerMeta=summary,
                                    )
                                )

            tasks = [asyncio.create_task(_worker_loop(s)) for s in range(effective_concurrency)]
        else:
            sem = asyncio.Semaphore(effective_concurrency)
            slot_pool: asyncio.Queue[int] = asyncio.Queue()
            for s in range(effective_concurrency):
                slot_pool.put_nowait(s)

            async def _item_runner(item_idx: int, item: Any) -> None:
                nonlocal succeeded_count, failed_count
                worker_id = f"instance_{item_idx + 1}" if dispatch_mode == "multi_identity" else f"item_{item_idx + 1}"
                label_prefix = "Instance" if dispatch_mode == "multi_identity" else "Item"
                async with sem:
                    if self._stop_requested or abort_event.is_set():
                        return
                    await self._wait_if_paused()
                    if self._stop_requested or abort_event.is_set():
                        return
                    slot = await slot_pool.get()
                    item_t0 = time.perf_counter()
                    item_traces: list[StepTrace] = []
                    attempts_used = 0
                    item_ok = False
                    last_err_msg: str | None = None
                    last_meta: dict[str, Any] = {}
                    exclude_seeds: set[int] = set()
                    try:
                        while attempts_used <= retry_on_error and not self._stop_requested and not abort_event.is_set():
                            await self._wait_if_paused()
                            attempts_used += 1
                            seq_idx = item_idx + (attempts_used - 1) * max(1, len(task_items))
                            worker_sess: BrowserSession | None = None
                            identity_meta: dict[str, Any] = {}
                            target_traces = traces if is_step_debug else item_traces
                            try:
                                async with AsyncExitStack() as stack:
                                    worker_sess, identity_meta = await _open_worker_session(
                                        stack, slot, seq_idx, exclude_seeds=exclude_seeds
                                    )
                                    last_meta = dict(identity_meta)
                                    if identity_meta.get("seed") is not None:
                                        exclude_seeds.add(int(identity_meta["seed"]))
                                    await _run_item_once(
                                        worker_sess,
                                        identity_meta,
                                        slot=slot,
                                        worker_id=worker_id,
                                        item_idx=item_idx,
                                        item=item,
                                        attempt=attempts_used,
                                        target_traces=target_traces,
                                    )
                                    item_ok = True
                                    async with progress_lock:
                                        succeeded_count += 1
                                    await _emit_progress(worker_sess, slot, item_idx)
                                    break
                            except (asyncio.CancelledError, StepReached):
                                raise
                            except Exception as exc:
                                last_err_msg = str(exc)
                                if attempts_used <= retry_on_error:
                                    continue
                                async with progress_lock:
                                    failed_count += 1
                                    error_records.append(
                                        {
                                            "index": item_idx,
                                            "workerId": worker_id,
                                            "slot": slot,
                                            "seed": identity_meta.get("seed"),
                                            "error": str(exc),
                                        }
                                    )
                                _trigger_abort(exc)
                                await _emit_progress(worker_sess, slot, item_idx)
                                break
                    finally:
                        slot_pool.put_nowait(slot)
                        summary = {
                            "workerId": worker_id,
                            "slot": slot,
                            "itemIndex": item_idx,
                            "seed": last_meta.get("seed"),
                            "platform": last_meta.get("platform", ""),
                            "profileName": last_meta.get("profileName", ""),
                            "proxyLabel": last_meta.get("proxyLabel", ""),
                            "exitIp": last_meta.get("exitIp", ""),
                            "countryCode": last_meta.get("countryCode", ""),
                            "attempts": attempts_used,
                            "tasksProcessed": 1,
                            "succeeded": 1 if item_ok else 0,
                            "failed": 0 if item_ok else 1,
                        }
                        if attempts_used > 0:
                            async with progress_lock:
                                worker_summaries.append(summary)
                                if not is_step_debug:
                                    group_traces.append(
                                        StepTrace(
                                            nodeId=f"{node.id}__item_{item_idx}",
                                            slug=f"{node.slug}_i{item_idx + 1}",
                                            nodeType="cloak.swarm_worker",
                                            label=f"{label_prefix} #{item_idx + 1}",
                                            status="success" if item_ok else "error",
                                            durationMs=round((time.perf_counter() - item_t0) * 1000, 1),
                                            output=summary,
                                            error=last_err_msg if not item_ok else None,
                                            iteration=item_idx,
                                            children=item_traces or None,
                                            workerMeta=summary,
                                        )
                                    )

            tasks = [asyncio.create_task(_item_runner(i, item)) for i, item in enumerate(task_items)]

        for t in tasks:
            self._active_swarm_tasks.add(t)
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res_item in results:
                if isinstance(res_item, StepReached):
                    raise res_item
            for res_item in results:
                if isinstance(res_item, Exception) and not isinstance(res_item, asyncio.CancelledError):
                    async with progress_lock:
                        failed_count += 1
                        error_records.append(
                            {
                                "index": -1,
                                "workerId": "swarm_task",
                                "slot": -1,
                                "seed": None,
                                "error": str(res_item),
                            }
                        )
                    if first_fatal_error is None:
                        first_fatal_error = res_item
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for t in tasks:
                self._active_swarm_tasks.discard(t)

        def _order_key(rec: dict[str, Any]) -> tuple[int, int]:
            item_i = rec.get("itemIndex")
            slot_i = rec.get("slot")
            return (
                int(item_i) if item_i is not None else 0,
                int(slot_i) if slot_i is not None else 0,
            )

        worker_summaries.sort(key=_order_key)
        error_records.sort(key=lambda r: int(r.get("index", 0)))
        if child_traces is not None and not is_step_debug:
            group_traces.sort(key=lambda tr: _order_key(tr.workerMeta or {}))
            child_traces.extend(group_traces)

        if first_fatal_error is not None and not self._stop_requested:
            raise first_fatal_error

        collected: list[Any] = []
        for idx in range(len(task_items)):
            if idx in collected_by_index:
                collected.extend(collected_by_index[idx])

        return {
            "dispatchMode": dispatch_mode,
            "concurrency": effective_concurrency,
            "totalTasks": len(task_items),
            "succeeded": succeeded_count,
            "failed": failed_count,
            "collected": collected,
            "workers": worker_summaries,
            "errors": error_records,
        }

    async def _exec_try_catch(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
    ) -> dict[str, Any]:
        entry_ids = compiled.container_entry_ids(node.id)
        try:
            if entry_ids:
                await self._exec_chain(entry_ids, compiled, session, scope.fork(), run_id, traces, datasets, node_outputs)
            return {"ok": True, "error": None}
        except (LoopBreakSignal, LoopContinueSignal, StepReached):
            raise
        except Exception as exc:
            err_shot = None
            if node.config.get("captureScreenshotOnError", True):
                try:
                    page = session.current_page
                    if not page.is_closed():
                        raw = await page.screenshot(type="jpeg", quality=75, animations="disabled")
                        err_shot = session.artifacts.save_bytes(raw, f"error_{node.slug}.jpg")
                except Exception:
                    pass

            err_payload = {
                "message": str(exc),
                "nodeSlug": node.slug,
                "screenshot": err_shot,
            }
            catch_targets = compiled.next_targets(node.id, "catch")
            if catch_targets:
                catch_scope = scope.fork({"$error": err_payload, "error": err_payload})
                await self._exec_chain(catch_targets, compiled, session, catch_scope, run_id, traces, datasets, node_outputs)
            return {"ok": False, "error": err_payload}

    async def _exec_loop(
        self,
        node: GFlowNode,
        compiled: CompiledWorkflow,
        session: BrowserSession,
        scope: ExecutionScope,
        run_id: str,
        traces: list[StepTrace],
        datasets: dict[str, list[Any]],
        node_outputs: dict[str, Any],
    ) -> dict[str, Any]:
        cfg = node.config
        loop_mode = canonical_loop_mode(resolve_value(cfg.get("loopMode", "forEachData"), scope))
        max_iters = max(1, int(resolve_value(cfg.get("maxIterations", 10), scope) or 10))
        if self.max_iterations_cap is not None:
            max_iters = min(max_iters, self.max_iterations_cap)

        collect_expr = str(cfg.get("collectFrom") or "").strip()
        entry_ids = compiled.container_entry_ids(node.id)
        collected: list[Any] = []
        iterations_ran = 0

        async def _run_one_iteration(
            idx: int,
            item: Any,
            total_hint: int,
            iter_session: BrowserSession,
            loop_el: Any = None,
        ) -> None:
            nonlocal iterations_ran
            loop_ctx = {
                "item": item,
                "index": idx,
                "page": idx + 1,
                "isFirst": idx == 0,
                "isLast": idx == total_hint - 1 if total_hint > 0 else False,
            }
            iter_scope = scope.fork(
                bindings={"$loop": loop_ctx, "loop": loop_ctx, node.slug: loop_ctx},
                loop_element=loop_el,
            )
            await self._emit(
                ActuatorEvent(
                    event="loop.iteration",
                    runId=run_id,
                    sessionId=iter_session.session_id,
                    nodeId=node.id,
                    slug=node.slug,
                    output={"index": idx, "item": item if not loop_el else f"<Element #{idx}>"},
                )
            )
            if entry_ids:
                await self._exec_chain(entry_ids, compiled, iter_session, iter_scope, run_id, traces, datasets, node_outputs)
            iterations_ran += 1
            if collect_expr:
                val = evaluate_safe_expression(collect_expr, iter_scope)
                unwrapped = _unwrap_items_if_envelope(val)
                if isinstance(unwrapped, list):
                    collected.extend(unwrapped)
                elif unwrapped is not None:
                    collected.append(unwrapped)

        if loop_mode == "forEachData":
            raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
            data_list = list(raw_items) if isinstance(raw_items, (list, tuple)) else ([] if raw_items is None else [raw_items])
            data_list = data_list[:max_iters]
            concurrency = max(1, int(resolve_value(cfg.get("concurrency", 1), scope) or 1))

            if concurrency > 1 and len(data_list) > 1 and node.id not in self._step_containers:
                await session.ensure_started()
                sem = asyncio.Semaphore(concurrency)

                async def _concurrent_worker(idx: int, item: Any) -> None:
                    async with sem:
                        if self._stop_requested:
                            return
                        assert session.context is not None
                        worker_sess = BrowserSession(
                            session_id=session.session_id,
                            provider=session.provider,
                            headless=session.headless,
                            artifact_dir=str(session.artifacts.root_dir),
                        )
                        worker_sess.context = session.context
                        worker_sess.artifacts = session.artifacts
                        worker_sess.network_taps = session.network_taps
                        session.share_preview_with(worker_sess)
                        worker_page = await session.context.new_page()
                        worker_sess.push_page(worker_page)
                        worker_sess._started = True
                        try:
                            await _run_one_iteration(idx, item, len(data_list), worker_sess)
                            worker_sess.transfer_retained_pages_to(session)
                        except (LoopBreakSignal, LoopContinueSignal):
                            return
                        finally:
                            await worker_sess.close_pages()

                workers = [asyncio.create_task(_concurrent_worker(i, item)) for i, item in enumerate(data_list)]
                try:
                    await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        if not worker.done():
                            worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
            else:
                for idx, item in enumerate(data_list):
                    if self._stop_requested:
                        break
                    try:
                        await _run_one_iteration(idx, item, len(data_list), session)
                    except LoopContinueSignal:
                        continue
                    except LoopBreakSignal:
                        break

        elif loop_mode == "forEachElement":
            page = await session.ensure_started()
            el_spec = resolve_value(cfg.get("elementLocator", {}), scope)
            raw_loc, _ = await resolve_smart_locator(page, el_spec, loop_element=scope.loop_element, apply_nth=False)
            total_els = min(await raw_loc.count(), max_iters)
            for idx in range(total_els):
                if self._stop_requested:
                    break
                try:
                    await _run_one_iteration(idx, {"index": idx}, total_els, session, loop_el=raw_loc.nth(idx))
                except LoopContinueSignal:
                    continue
                except LoopBreakSignal:
                    break

        elif loop_mode == "pagination":
            page = await session.ensure_started()
            page_wait_ms = max(0, int(resolve_value(cfg.get("pageWaitMs", 1200), scope) or 1200))
            for page_idx in range(max_iters):
                if self._stop_requested:
                    break
                try:
                    await _run_one_iteration(page_idx, {"page": page_idx + 1, "url": page.url}, max_iters, session)
                except LoopContinueSignal:
                    pass
                except LoopBreakSignal:
                    break

                if page_idx >= max_iters - 1:
                    break

                next_spec = resolve_value(cfg.get("nextPageLocator", {}), scope)
                if not str(next_spec.get("selector") or "").strip():
                    break
                next_loc, _ = await resolve_smart_locator(page, next_spec, apply_nth=True)
                try:
                    if await next_loc.count() == 0 or not await next_loc.is_visible():
                        break
                    is_disabled = await next_loc.evaluate(
                        """el => el.hasAttribute('disabled')
                            || el.getAttribute('aria-disabled') === 'true'
                            || (typeof el.className === 'string' && el.className.toLowerCase().includes('disabled'))"""
                    )
                    if is_disabled:
                        break
                    await next_loc.scroll_into_view_if_needed(timeout=3000)
                    try:
                        await next_loc.click(timeout=min(node.policy.timeoutMs, 8000))
                    except Exception:
                        await next_loc.click(force=True, timeout=5000)
                    await page.wait_for_load_state("domcontentloaded", timeout=node.policy.timeoutMs)
                    if page_wait_ms > 0:
                        await asyncio.sleep(page_wait_ms / 1000.0)
                except Exception:
                    break

        elif loop_mode == "while":
            expr = str(cfg.get("whileExpression") or "").strip()
            for idx in range(max_iters):
                if self._stop_requested or not expr:
                    break
                if not bool(evaluate_safe_expression(expr, scope)):
                    break
                try:
                    await _run_one_iteration(idx, idx, max_iters, session)
                except LoopContinueSignal:
                    continue
                except LoopBreakSignal:
                    break

        elif loop_mode == "count":
            for idx in range(max_iters):
                if self._stop_requested:
                    break
                try:
                    await _run_one_iteration(idx, idx, max_iters, session)
                except LoopContinueSignal:
                    continue
                except LoopBreakSignal:
                    break
        else:
            raise ValueError(f"未知循环模式 {loop_mode!r}，请使用 forEachData、forEachElement、pagination、while 或 count。")

        return {"iterations": iterations_ran, "collected": collected}
