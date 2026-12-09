"""Executor for Category 3: Synchronization (`wait.until`)."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any
from playwright.async_api import expect

from geefox_actuator.browser.locator import resolve_smart_locator
from geefox_actuator.browser.session import BrowserSession, matches_url_pattern
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


async def exec_wait_until(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    timeout = node.policy.timeoutMs
    wait_mode = str(resolve_value(cfg.get("waitMode", "selectorState"), scope) or "selectorState")
    t0 = time.perf_counter()

    if wait_mode == "delay":
        base_ms = max(0, int(resolve_value(cfg.get("delayMs", 1000), scope) or 1000))
        jitter_ms = max(0, int(resolve_value(cfg.get("jitterMs", 0), scope) or 0))
        total_ms = base_ms + (random.randint(0, jitter_ms) if jitter_ms > 0 else 0)
        await asyncio.sleep(total_ms / 1000.0)
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"matched": True, "elapsedMs": elapsed_ms}

    page = await session.ensure_started()
    if wait_mode == "loadState":
        state = str(resolve_value(cfg.get("loadState", "networkidle"), scope) or "networkidle")
        await page.wait_for_load_state(state=state, timeout=timeout)  # type: ignore[arg-type]
    elif wait_mode == "urlMatch":
        pattern = str(resolve_value(cfg.get("urlPattern", ""), scope) or "")
        await page.wait_for_url(pattern, timeout=timeout)
    elif wait_mode == "jsFunction":
        predicate = str(resolve_value(cfg.get("jsPredicate", ""), scope) or "")
        polling_ms = int(resolve_value(cfg.get("pollingMs", 200), scope) or 200)
        await page.wait_for_function(predicate, polling=polling_ms, timeout=timeout)
    else:
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
        el_state = str(resolve_value(cfg.get("elementState", "visible"), scope) or "visible")
        await loc.wait_for(state=el_state, timeout=timeout)  # type: ignore[arg-type]

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    return {"matched": True, "elapsedMs": elapsed_ms}


async def exec_wait_assert(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    assertion = resolve_value(cfg.get("assertion", "visible"), scope)
    # Playwright interprets 0 as no timeout. Use a bounded attempt for assertion nodes.
    timeout = max(1, node.policy.timeoutMs)
    expected = None
    start = time.perf_counter()

    if assertion == "title":
        expected = str(resolve_value(cfg.get("expectedText", ""), scope))
        await expect(page).to_have_title(expected, timeout=timeout)
    elif assertion == "url":
        expected = str(resolve_value(cfg.get("expectedText", ""), scope) or "")
        if not expected:
            raise ValueError("URL 断言需要填写网址或匹配模式。")
        await page.wait_for_url(lambda url: matches_url_pattern(url, expected), wait_until="commit", timeout=timeout)
    elif assertion in ("visible", "hidden", "enabled", "editable", "checked", "text", "containsText", "count"):
        spec = resolve_value(cfg.get("locator", {}), scope)
        locator, _ = await resolve_smart_locator(
            page, spec, loop_element=scope.loop_element, apply_nth=assertion != "count"
        )
        subject = expect(locator)
        if assertion == "count":
            expected = int(resolve_value(cfg.get("expectedCount", 1), scope))
            if expected < 0:
                raise ValueError("元素数量不能小于 0。")
            await subject.to_have_count(expected, timeout=timeout)
        elif assertion in ("text", "containsText"):
            expected = str(resolve_value(cfg.get("expectedText", ""), scope))
            check_text = subject.to_have_text if assertion == "text" else subject.to_contain_text
            await check_text(expected, timeout=timeout)
        else:
            checks = {
                "visible": subject.to_be_visible, "hidden": subject.to_be_hidden,
                "enabled": subject.to_be_enabled, "editable": subject.to_be_editable,
                "checked": subject.to_be_checked,
            }
            await checks[assertion](timeout=timeout)
    else:
        raise ValueError(f"未知的断言条件: {assertion!r}")

    return {"matched": True, "assertion": assertion, "expected": expected,
            "elapsedMs": round((time.perf_counter() - start) * 1000, 1)}
