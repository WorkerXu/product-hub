"""Share the current Chromium preview between subscribers without buffering old images."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from playwright.async_api import Error as PlaywrightError, Page

from geefox_actuator.browser.session import BrowserSession

VIEWPORT_JS = """() => ({ width: innerWidth, height: innerHeight, scrollX, scrollY })"""
PreviewTarget = tuple[BrowserSession, Page, str]


class PreviewStream:
    def __init__(self, get_session: Callable[[], BrowserSession | None]) -> None:
        self.get_session = get_session
        self.subscribers: dict[asyncio.Queue[bytes | None], bool] = {}
        self.latest: bytes | None = None
        self.sequence = 0
        self.task: asyncio.Task | None = None

    def subscribe(self, *, interactive: bool) -> asyncio.Queue[bytes | None]:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=1)
        self.subscribers[queue] = interactive
        queue.put_nowait(self.latest)
        if self.task is None:
            self.task = asyncio.create_task(self._run())
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        self.subscribers.pop(queue, None)
        if not self.subscribers and self.task:
            task, self.task = self.task, None
            self.latest = None
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def _publish(self, packet: bytes | None) -> None:
        self.latest = packet
        for queue in self.subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(packet)

    def _target(self) -> PreviewTarget | None:
        session = self.get_session()
        if session and (target := session.preview_page()):
            source, page = target
            if page.url and page.url != "about:blank":
                return source, page, source.page_version_for(page)
        return None

    def _frame(self, target: PreviewTarget, data: bytes, viewport: dict[str, float], source: str) -> None:
        if self._target() != target:
            return
        self.sequence += 1
        _, page, page_version = target
        meta = json.dumps({"sequence": self.sequence, "url": page.url, "pageVersion": page_version,
                           "viewport": viewport, "source": source}, separators=(",", ":")).encode()
        self._publish(len(meta).to_bytes(4, "big") + meta + data)

    async def _screencast(self, target: PreviewTarget) -> None:
        session, page, _ = target
        cdp = await page.context.new_cdp_session(page)
        frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        acknowledgements: set[asyncio.Task] = set()

        async def ack(frame_id: int) -> None:
            with suppress(PlaywrightError):
                await cdp.send("Page.screencastFrameAck", {"sessionId": frame_id})

        def receive(event: dict[str, Any]) -> None:
            task = asyncio.create_task(ack(event["sessionId"]))
            acknowledgements.add(task)
            task.add_done_callback(acknowledgements.discard)
            if frames.full():
                frames.get_nowait()
            frames.put_nowait(event)

        cdp.on("Page.screencastFrame", receive)
        try:
            await asyncio.wait_for(cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70,
                                                                  "maxWidth": 1280, "maxHeight": 1000}), timeout=2)
            seen_revision = session.browser_revision
            snapshot_at = time.monotonic() + .2
            while self._target() == target:
                try:
                    event = await asyncio.wait_for(frames.get(), timeout=0.08)
                except TimeoutError:
                    if session.browser_revision != seen_revision and not snapshot_at:
                        snapshot_at = time.monotonic() + .2
                    if snapshot_at and time.monotonic() >= snapshot_at:
                        seen_revision = session.browser_revision
                        snapshot_at = 0
                        await self._snapshot(target)
                    continue
                metadata = event["metadata"]
                if abs(metadata["pageScaleFactor"] - 1) > .01 or abs(metadata["offsetTop"]) > .5:
                    raise ValueError("Scaled browser viewport needs screenshot coordinates")
                viewport = {"width": metadata["deviceWidth"], "height": metadata["deviceHeight"],
                            "scrollX": metadata["scrollOffsetX"], "scrollY": metadata["scrollOffsetY"]}
                self._frame(target, base64.b64decode(event["data"]), viewport, "screencast")
                seen_revision = session.browser_revision
                snapshot_at = 0
                await asyncio.sleep(1 / (24 if any(self.subscribers.values()) else 8))
        finally:
            cdp.remove_listener("Page.screencastFrame", receive)
            for task in acknowledgements:
                task.cancel()
            with suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(cdp.send("Page.stopScreencast"), timeout=.5)
            with suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(cdp.detach(), timeout=1)

    async def _snapshot(self, target: PreviewTarget) -> None:
        _, page, _ = target
        with suppress(PlaywrightError):
            viewport = await page.evaluate(VIEWPORT_JS)
            frame = await BrowserSession.capture_page(page, 65, live=True)
            if frame and self._target() == target and viewport == await page.evaluate(VIEWPORT_JS):
                self._frame(target, frame, viewport, "snapshot")

    async def _snapshots(self, target: PreviewTarget) -> None:
        while self._target() == target:
            await self._snapshot(target)
            await asyncio.sleep(0.2)

    async def _run(self) -> None:
        while True:
            target = self._target()
            if target is None:
                if self.latest is not None:
                    self._publish(None)
                await asyncio.sleep(0.05)
                continue
            self._publish(None)
            try:
                await self._screencast(target)
            except (PlaywrightError, TimeoutError, ValueError):
                await self._snapshots(target)
