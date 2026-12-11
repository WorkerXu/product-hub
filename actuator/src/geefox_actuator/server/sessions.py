"""Browser lifetime for HTTP operations, Agent turns and the visible preview."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket

from geefox_actuator.browser.provider import NoBrowserProvider
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.debug import CHECKPOINT_TTL_SECONDS, StepCheckpoint
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.engine.step_context import StepHistory

LEASE_SECONDS = 45


def workflow_session_id(workspace_id: str, workflow_id: str) -> str:
    return f"{workspace_id}_{workflow_id.encode().hex()}"


@dataclass
class SessionActivity:
    pending: int = 0
    idle_until: float = 0
    disconnected_until: float | None = None
    debug_until: float = 0
    leases: dict[str, float] = field(default_factory=dict)


class SessionHub:
    def __init__(self, artifact_dir: str = "artifacts") -> None:
        self.artifact_dir = Path(artifact_dir).resolve()
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.sessions: dict[str, BrowserSession] = {}
        self.runners: dict[str, tuple[ActuatorRunner, asyncio.Task]] = {}
        self.checkpoints: dict[str, dict[str, StepCheckpoint]] = {}
        self.human_checkpoints: dict[str, tuple[asyncio.Event, dict[str, Any]]] = {}
        self.step_histories: dict[str, StepHistory] = {}
        self.ws_subscribers: dict[str, set[WebSocket]] = {}
        self.preview_event_subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self.active_preview_checkpoints: dict[str, dict[str, Any]] = {}
        self.activity: dict[str, SessionActivity] = {}
        self.idle_seconds = float(os.getenv("GEEFOX_BROWSER_IDLE_SECONDS", "900"))
        self.disconnect_seconds = float(os.getenv("GEEFOX_BROWSER_DISCONNECT_SECONDS", "90"))
        self.lock = asyncio.Lock()
        self.closing: set[asyncio.Task] = set()

    def resolve_human_checkpoint(
        self,
        checkpoint_id: str,
        *,
        action: str = "resume",
        user_inputs: dict[str, Any] | None = None,
    ) -> bool:
        entry = self.human_checkpoints.get(checkpoint_id)
        if entry is None:
            return False
        event, payload = entry
        payload["action"] = action
        payload["userInputs"] = dict(user_inputs or {})
        event.set()
        return True

    @asynccontextmanager
    async def use(
        self,
        session_id: str | None,
        *,
        headless: bool = True,
        create: bool = True,
        require_browser: bool = True,
    ):
        async with self.lock:
            session = self.sessions.get(session_id) if session_id else None
            if session is None and create:
                provider = None if require_browser else NoBrowserProvider()
                session = BrowserSession(
                    session_id=session_id,
                    provider=provider,
                    headless=headless,
                    artifact_dir=self.artifact_dir,
                )
                self.sessions[session.session_id] = session
            if session is not None:
                activity = self.activity.setdefault(session.session_id, SessionActivity())
                activity.pending += 1

        if session is None:
            yield None
            return
        try:
            async with session.execution_lock:
                yield session
        finally:
            # No suspension between the count and deadline updates.
            activity.pending -= 1
            activity.idle_until = time.monotonic() + self.idle_seconds

    @asynccontextmanager
    async def use_for_preview(
        self,
        session_id: str | None,
        *,
        headless: bool = True,
        create: bool = True,
        require_awaiting_human: bool = False,
    ):
        """Allow live preview interactions while the active workflow pauses at a human checkpoint."""
        awaiting = False
        session: BrowserSession | None = None
        activity: SessionActivity | None = None
        async with self.lock:
            session = self.sessions.get(session_id) if session_id else None
            if session is not None and session.awaiting_human:
                awaiting = True
                activity = self.activity.setdefault(session.session_id, SessionActivity())
                activity.pending += 1
            elif require_awaiting_human:
                if session is None:
                    session = None
                else:
                    raise PermissionError("当前仅在人工介入等待点暂停时允许接管操作。")

        if awaiting and session is not None and activity is not None:
            try:
                async with session.preview_lock:
                    yield session
            finally:
                activity.pending -= 1
                activity.idle_until = time.monotonic() + self.idle_seconds
            return

        if require_awaiting_human:
            yield None
            return

        async with self.use(session_id, headless=headless, create=create) as regular_session:
            yield regular_session

    async def set_lease(self, session_id: str, lease: str, active: bool) -> None:
        async with self.lock:
            if active:
                activity = self.activity.setdefault(session_id, SessionActivity())
                activity.leases[lease] = time.monotonic() + LEASE_SECONDS
            else:
                activity = self.activity.get(session_id)
                if activity and activity.leases.pop(lease, None) is not None:
                    activity.idle_until = time.monotonic() + self.idle_seconds

    def retain_checkpoint(self, session_id: str) -> None:
        self.activity[session_id].debug_until = time.monotonic() + CHECKPOINT_TTL_SECONDS

    def subscribe(self, session_id: str, ws: WebSocket) -> None:
        self.ws_subscribers.setdefault(session_id, set()).add(ws)
        if activity := self.activity.get(session_id):
            activity.disconnected_until = None

    def unsubscribe(self, session_id: str, ws: WebSocket, *, switched_workflow: bool = False) -> None:
        if subscribers := self.ws_subscribers.get(session_id):
            subscribers.discard(ws)
            if not subscribers:
                self.ws_subscribers.pop(session_id)
                if not switched_workflow and (activity := self.activity.get(session_id)):
                    activity.disconnected_until = time.monotonic() + self.disconnect_seconds

    def subscribe_preview_events(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self.preview_event_subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe_preview_events(self, session_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        if subscribers := self.preview_event_subscribers.get(session_id):
            subscribers.discard(queue)
            if not subscribers:
                self.preview_event_subscribers.pop(session_id, None)

    async def broadcast_preview_event(self, session_id: str, payload: dict[str, Any]) -> None:
        evt_type = str(payload.get("type") or payload.get("event") or "")
        if evt_type == "checkpoint.waiting" and isinstance(payload.get("checkpoint"), dict):
            self.active_preview_checkpoints[session_id] = dict(payload["checkpoint"])
        elif evt_type in ("checkpoint.resolved", "session.ended"):
            self.active_preview_checkpoints.pop(session_id, None)
        for queue in list(self.preview_event_subscribers.get(session_id, ())):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(dict(payload))
            except asyncio.QueueFull:
                pass

    async def broadcast(self, session_id: str, payload: dict[str, Any]) -> None:
        for ws in list(self.ws_subscribers.get(session_id, ())):
            try:
                await ws.send_json(payload)
            except Exception:
                self.unsubscribe(session_id, ws)

    async def _close(self, session: BrowserSession) -> None:
        await session.close()
        await self.broadcast(session.session_id, {"event": "browser.reclaimed", "sessionId": session.session_id,
                                                  "generation": session.generation})

    def _retire(self, session_id: str) -> asyncio.Task | None:
        self.checkpoints.pop(session_id, None)
        self.step_histories.pop(session_id, None)
        self.activity.pop(session_id, None)
        self.active_preview_checkpoints.pop(session_id, None)
        if session := self.sessions.pop(session_id, None):
            task = asyncio.create_task(self._close(session))
            self.closing.add(task)
            task.add_done_callback(self.closing.discard)
            return task
        return None

    async def delete(self, session_id: str) -> bool:
        async with self.lock:
            activity = self.activity.get(session_id)
            if activity and (activity.pending or any(t > time.monotonic() for t in activity.leases.values())):
                return False
            task = self._retire(session_id)
        if task:
            await asyncio.shield(task)
        return True

    async def reclaim_idle(self) -> None:
        now = time.monotonic()
        async with self.lock:
            for sid, activity in list(self.activity.items()):
                activity.leases = {lease: until for lease, until in activity.leases.items() if until > now}
                if activity.pending or activity.leases:
                    continue
                idle_until = min(activity.idle_until, activity.disconnected_until) if activity.disconnected_until is not None else activity.idle_until
                if sid not in self.sessions or now >= max(idle_until, activity.debug_until):
                    self._retire(sid)

    async def sweep(self) -> None:
        while True:
            await asyncio.sleep(5)
            await self.reclaim_idle()

    async def close_all(self) -> None:
        async with self.lock:
            for sid in list(self.activity):
                self._retire(sid)
        await asyncio.gather(*self.closing, return_exceptions=True)
