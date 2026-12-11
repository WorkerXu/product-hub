"""Lightweight revision tracker and SSE change broadcaster for Product Hub Web sync.

New module for Product Hub (2026-12-09), licensed under the GeeFox Dual License (LICENSE).
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, AsyncIterator

from geefox_actuator.models.events import utc_now_iso


class ChangeBroadcaster:
    """Thread-safe monotonic revision counter + fan-out broadcaster for SSE subscribers."""

    def __init__(self, max_queue_size: int = 64) -> None:
        self._lock = threading.Lock()
        self._revision: int = 0
        self._updated_at: str = utc_now_iso()
        self._max_queue_size = max(8, int(max_queue_size))
        self._subscribers: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = {}
        self._next_sub_id = 1

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "revision": self._revision,
                "updatedAt": self._updated_at,
                "subscribers": len(self._subscribers),
            }

    def publish(
        self,
        topic: str,
        action: str = "changed",
        *,
        entity_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            self._revision += 1
            rev = self._revision
            self._updated_at = now
            payload: dict[str, Any] = {
                "revision": rev,
                "topic": topic,
                "action": action,
                "entityId": entity_id,
                "meta": meta or {},
                "timestamp": now,
            }
            targets = list(self._subscribers.values())

        for loop, queue in targets:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._enqueue_nowait, queue, payload)
            except RuntimeError:
                continue
        return rev

    @staticmethod
    def _enqueue_nowait(queue: asyncio.Queue[dict[str, Any]], item: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    async def subscribe(self) -> AsyncIterator[dict[str, str]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            self._subscribers[sub_id] = (loop, queue)
            hello = {
                "revision": self._revision,
                "updatedAt": self._updated_at,
            }
        try:
            yield {"event": "hello", "data": json.dumps(hello, ensure_ascii=False)}
            while True:
                evt = await queue.get()
                yield {
                    "event": "change",
                    "id": str(evt["revision"]),
                    "data": json.dumps(evt, ensure_ascii=False, default=str),
                }
        finally:
            with self._lock:
                self._subscribers.pop(sub_id, None)
