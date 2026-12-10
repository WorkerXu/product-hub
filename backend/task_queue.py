"""FIFO admission for Desktop task runs, backed by the same SQLite history."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
from pathlib import Path
import sqlite3
import sys
from typing import Any, Awaitable, Callable, Iterator

from backend.code_flow_schema import is_code_flow_workflow
from backend.store import DesktopStore

log = logging.getLogger(__name__)


@contextmanager
def own_task_queue(data_dir: Path) -> Iterator[None]:
    # The OS releases the lock even when the sidecar exits unexpectedly.
    with (data_dir / "task-queue.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("该数据目录已由另一 GeeFox Desktop 后台服务使用。") from exc
        yield


@dataclass
class TaskExecution:
    record: dict[str, Any]
    request: dict[str, Any]
    has_live_request: bool = True
    stop_browser_run: Callable[[], None] | None = None
    interrupted: bool = False
    can_run: asyncio.Event = field(default_factory=asyncio.Event)
    active_steps: int = 0
    pause_waiters: int = 0
    on_pause_reached: Callable[[], None] | None = None
    session_id: str = ""
    runner: Any = None
    node_statuses: dict[str, str] = field(default_factory=dict)
    node_durations: dict[str, float] = field(default_factory=dict)
    node_errors: dict[str, str] = field(default_factory=dict)
    loop_iterations: dict[str, int] = field(default_factory=dict)
    active_nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_checkpoint: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.can_run.set()

    def acknowledge_pause(self) -> None:
        if self.pause_waiters and not self.can_run.is_set() and self.active_steps == 0 and self.on_pause_reached is not None:
            self.on_pause_reached()

    async def wait_until_running(self) -> None:
        if self.can_run.is_set():
            return
        self.pause_waiters += 1
        try:
            while not self.can_run.is_set():
                self.acknowledge_pause()
                await self.can_run.wait()
        finally:
            self.pause_waiters -= 1


class DesktopTaskQueue:
    def __init__(self, store: DesktopStore, execute: Callable[[TaskExecution], Awaitable[None]]) -> None:
        self.store = store
        self.execute = execute
        self.accepting = False
        self._active: dict[str, tuple[TaskExecution, asyncio.Task[None]]] = {}
        self._runtime_requests: dict[str, dict[str, Any]] = {}
        self._retry: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def register_runtime_request(self, run_id: str, request: dict[str, Any]) -> None:
        """Hold live unmasked runtime request payload in memory (never written raw to DB)."""
        self._runtime_requests[run_id] = dict(request)

    def start(self) -> None:
        self.accepting = True
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self.kick()

    def kick(self) -> None:
        if not self.accepting:
            return
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if self._loop is not None and not self._loop.is_closed() and current_loop is not self._loop:
            self._loop.call_soon_threadsafe(self.kick)
            return
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        try:
            limit = self.store.max_parallel_tasks()
            while len(self._active) < limit:
                claimed = self.store.claim_next_task(limit)
                if claimed is None:
                    break
                rec, db_req = claimed
                run_id = rec["runId"]
                live_req = self._runtime_requests.pop(run_id, None)
                has_live = isinstance(live_req, dict)
                effective_req = {**db_req, **live_req} if has_live else db_req
                execution = TaskExecution(rec, effective_req, has_live_request=has_live)
                execution.on_pause_reached = lambda key=run_id: self.store.set_task_state(key, ("pausing",), "paused")
                task = asyncio.create_task(self.execute(execution))
                self._active[run_id] = (execution, task)
                task.add_done_callback(lambda done, key=run_id: self._finished(key, done))
        except sqlite3.Error:
            log.exception("Could not claim a Desktop task; retrying")
            self._retry = asyncio.get_running_loop().call_later(1, self.kick)

    def _finished(self, run_id: str, task: asyncio.Task[None]) -> None:
        current = self._active.pop(run_id, None)
        exc = None if task.cancelled() else task.exception()
        if current is not None and (task.cancelled() or exc is not None):
            execution, _ = current
            # A task cancelled before its coroutine entered still needs a terminal history row.
            try:
                self.store.finalize_task_run(
                    run_id, rule_id=execution.record["ruleId"],
                    status="failed" if execution.interrupted or exc else "stopped", duration_ms=0,
                    traces=[], datasets={},
                    error_message="桌面服务关闭，任务已中断。" if execution.interrupted else str(exc) if exc else None,
                )
            except KeyError:
                pass  # The terminal record may have been deleted while the browser was closing.
            except sqlite3.Error:
                log.exception("Could not terminate Desktop task %s", run_id)
        self.kick()

    def stop(self, run_id: str) -> bool:
        self._runtime_requests.pop(run_id, None)
        if self.store.cancel_queued_task(run_id):
            self.kick()
            return True
        current = self._active.get(run_id)
        if current is None or self.store.task_status(run_id) not in ("running", "pausing", "paused"):
            return False
        self._cancel(*current)
        return True

    def is_code_flow_task(self, run_id: str) -> bool:
        current = self._active.get(run_id)
        if current is None:
            return False
        execution, _ = current
        return execution.record.get("flowKind") == "code" or is_code_flow_workflow(
            execution.record.get("workflowSnapshot")
        )

    def pause(self, run_id: str) -> bool:
        current = self._active.get(run_id)
        if current is None or current[1].done() or current[1].cancelling():
            return False
        if self.is_code_flow_task(run_id):
            return False
        if not self.store.set_task_state(run_id, ("running",), "pausing"):
            return False
        current[0].can_run.clear()
        return True

    def resume(self, run_id: str) -> bool:
        current = self._active.get(run_id)
        if current is None or current[1].done() or current[1].cancelling():
            return False
        if not self.store.set_task_state(run_id, ("pausing", "paused"), "running"):
            return False
        current[0].can_run.set()
        return True

    def live_summary(self, run_id: str) -> dict[str, Any] | None:
        current = self._active.get(run_id)
        if current is None:
            return None
        execution, _ = current
        return {
            "sessionId": execution.session_id or None,
            "activeCheckpoint": dict(execution.active_checkpoint) if execution.active_checkpoint else None,
        }

    def live_detail(self, run_id: str) -> dict[str, Any] | None:
        current = self._active.get(run_id)
        if current is None:
            return None
        execution, _ = current
        live_stages = getattr(execution.runner, "live_stages", None)
        if isinstance(live_stages, list):
            datasets = getattr(execution.runner, "live_datasets", None)
            dataset_counts = getattr(execution.runner, "live_dataset_counts", None)
            total_rows = getattr(execution.runner, "live_total_rows", None)
            live_logs = getattr(execution.runner, "live_logs", None)
            return {
                "sessionId": execution.session_id or None,
                "activeCheckpoint": dict(execution.active_checkpoint) if execution.active_checkpoint else None,
                "liveState": {
                    "stages": [dict(s) for s in live_stages],
                },
                "traces": [dict(s) for s in live_stages],
                "stages": [dict(s) for s in live_stages],
                "datasets": {k: list(v) for k, v in datasets.items()} if isinstance(datasets, dict) else None,
                "datasetCounts": dict(dataset_counts) if isinstance(dataset_counts, dict) else None,
                "totalRows": int(total_rows) if isinstance(total_rows, int) else None,
                "logs": list(live_logs) if isinstance(live_logs, list) else None,
            }
        completed_traces = [
            trace.model_dump() if hasattr(trace, "model_dump") else dict(trace)
            for trace in (getattr(execution.runner, "live_traces", None) or ())
        ]
        traces = completed_traces + [dict(item) for item in execution.active_nodes.values()]
        datasets = getattr(execution.runner, "live_datasets", None)
        return {
            "sessionId": execution.session_id or None,
            "activeCheckpoint": dict(execution.active_checkpoint) if execution.active_checkpoint else None,
            "liveState": {
                "nodeStatuses": dict(execution.node_statuses),
                "nodeDurations": dict(execution.node_durations),
                "nodeErrors": dict(execution.node_errors),
                "loopIterations": dict(execution.loop_iterations),
                "activeNodeIds": list(execution.active_nodes.keys()),
            },
            "traces": traces,
            "datasets": {k: list(v) for k, v in datasets.items()} if isinstance(datasets, dict) else None,
        }

    def pending_checkpoints(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for run_id, (execution, _) in self._active.items():
            if not execution.active_checkpoint:
                continue
            items.append({
                "runId": run_id,
                "ruleId": execution.record.get("ruleId", ""),
                "ruleName": execution.record.get("ruleName", ""),
                "runtimeName": execution.record.get("runtimeName", ""),
                "sessionId": execution.session_id or None,
                "checkpoint": dict(execution.active_checkpoint),
            })
        return items

    @staticmethod
    def _cancel(execution: TaskExecution, task: asyncio.Task[None]) -> None:
        if not task.done() and not task.cancelling():
            if execution.stop_browser_run is not None:
                execution.stop_browser_run()
            task.cancel()

    async def close(self) -> None:
        self.accepting = False
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None
        active = list(self._active.values())
        for execution, task in active:
            execution.interrupted = True
            self._cancel(execution, task)
        await asyncio.gather(*(task for _, task in active), return_exceptions=True)
