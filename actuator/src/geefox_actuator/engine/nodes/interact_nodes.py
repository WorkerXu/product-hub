"""Executors for Category 2: Page Interaction (`interact.click`, `interact.input`, `interact.form`, `interact.scroll_mouse`, `interact.dom_patch`)."""

from __future__ import annotations

import asyncio
from typing import Any
from playwright.async_api import Dialog

from geefox_actuator.browser.humanize import (
    human_click_locator,
    human_click_point,
    human_drag_locator,
    human_hover_locator,
    human_move_to,
    human_scroll,
    human_scroll_to_locator,
    human_type_locator,
    resolve_effective_platform,
    resolve_session_humanize_preset,
    silent_sleep,
)
from geefox_actuator.browser.locator import resolve_smart_locator
from geefox_actuator.browser.session import BrowserSession, matches_url_pattern
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


async def _get_locator(raw_loc: Any, session: BrowserSession, scope: ExecutionScope, apply_nth: bool = True):
    resolved_spec = resolve_value(raw_loc, scope)
    page = await session.ensure_started()
    loc, _ = await resolve_smart_locator(
        page,
        resolved_spec,
        loop_element=scope.loop_element,
        apply_nth=apply_nth,
    )
    return loc


async def exec_interact_click(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    timeout = node.policy.timeoutMs
    loc = await _get_locator(cfg.get("locator", {}), session, scope)

    button = str(resolve_value(cfg.get("button", "left"), scope) or "left")
    click_count = int(resolve_value(cfg.get("clickCount", 1), scope) or 1)
    scroll_into_view = bool(resolve_value(cfg.get("scrollIntoView", True), scope))
    force = bool(resolve_value(cfg.get("force", False), scope))
    dialog_action = str(resolve_value(cfg.get("dialogAction", "none"), scope) or "none")
    dialog_prompt = str(resolve_value(cfg.get("dialogPromptText", ""), scope) or "")
    await_resp_pattern = str(resolve_value(cfg.get("awaitResponsePattern", ""), scope) or "").strip()
    await_nav = bool(resolve_value(cfg.get("awaitNavigation", False), scope))
    modifiers = resolve_value(cfg.get("modifiers", []), scope)
    if not isinstance(modifiers, list) or any(
        key not in ("Alt", "Control", "ControlOrMeta", "Meta", "Shift") for key in modifiers
    ):
        raise ValueError("点击组合键必须是 Alt、Control、ControlOrMeta、Meta 或 Shift。")

    click_options = {
        "button": button,
        "click_count": click_count,
        "force": force,
        "modifiers": modifiers or None,
        "timeout": timeout,
    }
    if resolve_value(cfg.get("trial", False), scope):
        await loc.click(trial=True, **click_options)
        return {"clicked": False, "actionable": True, "dialogMessage": "", "response": None}

    preset = resolve_session_humanize_preset(session, resolve_value(cfg.get("humanize", "inherit"), scope))
    platform = resolve_effective_platform(session)

    if scroll_into_view and preset == "off":
        try:
            await loc.scroll_into_view_if_needed(timeout=min(timeout, 5000))
        except Exception:
            pass

    dialog_messages: list[str] = []

    async def _on_dialog(dialog: Dialog) -> None:
        dialog_messages.append(dialog.message)
        if dialog_action == "dismiss":
            await dialog.dismiss()
        else:
            await dialog.accept(dialog_prompt if dialog_prompt else None)

    if dialog_action in ("accept", "dismiss"):
        page.on("dialog", _on_dialog)

    async def _perform_click() -> None:
        if preset != "off":
            await human_click_locator(
                page,
                loc,
                button=button,
                click_count=click_count,
                modifiers=modifiers or None,
                scroll_into_view=scroll_into_view,
                force=force,
                timeout=timeout,
                preset=preset,
                platform=platform,
            )
        else:
            await loc.click(**click_options)

    captured_resp: Any = None
    try:
        if await_resp_pattern:
            async with page.expect_response(
                lambda r: matches_url_pattern(r.url, await_resp_pattern),
                timeout=timeout,
            ) as resp_info:
                await _perform_click()
            resp = await resp_info.value
            try:
                captured_resp = await resp.json()
            except Exception:
                captured_resp = await resp.text()
        else:
            await _perform_click()

        if await_nav:
            await page.wait_for_load_state("domcontentloaded", timeout=timeout)
    finally:
        if dialog_action in ("accept", "dismiss"):
            try:
                page.remove_listener("dialog", _on_dialog)
            except Exception:
                pass

    return {
        "clicked": True,
        "actionable": True,
        "dialogMessage": dialog_messages[0] if dialog_messages else "",
        "response": captured_resp,
    }


async def exec_interact_keyboard(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    operation = resolve_value(cfg.get("operation", "press"), scope)
    if operation == "press":
        key = str(resolve_value(cfg.get("key", "Enter"), scope) or "")
        if not key:
            raise ValueError("请输入按键或组合键。")
        await page.keyboard.press(key)
    elif operation == "insertText":
        text = resolve_value(cfg.get("text", ""), scope)
        await page.keyboard.insert_text("" if text is None else str(text))
    else:
        raise ValueError(f"未知的键盘操作: {operation!r}")
    return {"operation": operation, "performed": True}


async def exec_interact_pointer(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    operation = resolve_value(cfg.get("operation", "click"), scope)
    preset = resolve_session_humanize_preset(session, resolve_value(cfg.get("humanize", "inherit"), scope))
    platform = resolve_effective_platform(session)
    if operation == "wheel":
        dx = float(resolve_value(cfg.get("deltaX", 0), scope))
        dy = float(resolve_value(cfg.get("deltaY", 500), scope))
        if preset != "off":
            await human_scroll(page, dx, dy, preset=preset, platform=platform)
        else:
            await page.mouse.wheel(dx, dy)
        return {"operation": operation, "deltaX": dx, "deltaY": dy}
    if operation not in ("click", "move"):
        raise ValueError(f"未知的鼠标操作: {operation!r}")

    x = float(resolve_value(cfg.get("x", 0), scope))
    y = float(resolve_value(cfg.get("y", 0), scope))
    if x < 0 or y < 0:
        raise ValueError("鼠标坐标必须相对于视口左上角，且不能小于 0。")
    if operation == "click":
        button = resolve_value(cfg.get("button", "left"), scope)
        if preset != "off":
            await human_click_point(page, x, y, button=button, preset=preset)
        else:
            await page.mouse.click(x, y, button=button)
    else:
        if preset != "off":
            await human_move_to(page, x, y, preset=preset)
        else:
            await page.mouse.move(x, y)
    return {"operation": operation, "x": x, "y": y}


async def exec_interact_focus(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    locator = await _get_locator(node.config.get("locator", {}), session, scope)
    operation = resolve_value(node.config.get("operation", "focus"), scope)
    actions = {"focus": locator.focus, "blur": locator.blur, "selectText": locator.select_text}
    action = actions.get(operation)
    if action is None:
        raise ValueError(f"未知的焦点操作: {operation!r}")
    await action(timeout=node.policy.timeoutMs)
    return {
        "operation": operation,
        "focused": await locator.evaluate(
            "element => element.getRootNode().activeElement === element", timeout=node.policy.timeoutMs
        ),
    }


async def exec_interact_input(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    timeout = node.policy.timeoutMs
    loc = await _get_locator(cfg.get("locator", {}), session, scope)
    mode = str(resolve_value(cfg.get("mode", "fill"), scope) or "fill")
    text = str(resolve_value(cfg.get("text", ""), scope) or "")
    key = str(resolve_value(cfg.get("key", "Enter"), scope) or "Enter")
    clear_first = bool(resolve_value(cfg.get("clearFirst", True), scope))
    char_delay = int(resolve_value(cfg.get("charDelayMs", 40), scope) or 40)
    press_enter = bool(resolve_value(cfg.get("pressEnterAfter", False), scope))
    preset = resolve_session_humanize_preset(session, resolve_value(cfg.get("humanize", "inherit"), scope))
    platform = resolve_effective_platform(session)

    if mode == "clear":
        await loc.clear(timeout=timeout)
        return {"value": ""}

    if mode == "pressKey":
        await loc.press(key, timeout=timeout)
        return {"value": key}

    if preset != "off" and mode in ("fill", "typeSequentially"):
        await human_type_locator(
            page,
            loc,
            text,
            clear_first=True if mode == "fill" else clear_first,
            char_delay_ms=char_delay if mode == "typeSequentially" else None,
            allow_typos=(mode == "typeSequentially" or preset == "careful"),
            press_enter=press_enter,
            timeout=timeout,
            preset=preset,
            platform=platform,
        )
        return {"value": text}

    if mode == "typeSequentially":
        if clear_first:
            await loc.clear(timeout=timeout)
        await loc.press_sequentially(text, delay=char_delay, timeout=timeout)
    else:
        await loc.fill(text, timeout=timeout)

    if press_enter:
        await loc.press("Enter", timeout=timeout)

    return {"value": text}


async def exec_interact_form(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    timeout = node.policy.timeoutMs
    loc = await _get_locator(cfg.get("locator", {}), session, scope)
    ctl_type = str(resolve_value(cfg.get("controlType", "select"), scope) or "select")

    if ctl_type == "checkbox":
        checked = bool(resolve_value(cfg.get("checked", True), scope))
        await loc.set_checked(checked, timeout=timeout)
        return {"result": checked}

    if ctl_type == "upload":
        raw_files = resolve_value(cfg.get("filePaths", ""), scope)
        if isinstance(raw_files, list):
            files = [str(f).strip() for f in raw_files if str(f).strip()]
        else:
            files = [f.strip() for f in str(raw_files or "").split(",") if f.strip()]
        await loc.set_input_files(files, timeout=timeout)
        return {"result": files}

    select_by = str(resolve_value(cfg.get("selectBy", "value"), scope) or "value")
    select_val = resolve_value(cfg.get("selectValue", ""), scope)
    if select_by == "index":
        selected = await loc.select_option(index=int(select_val or 0), timeout=timeout)
    elif select_by == "label":
        selected = await loc.select_option(label=str(select_val or ""), timeout=timeout)
    else:
        selected = await loc.select_option(value=str(select_val or ""), timeout=timeout)
    return {"result": selected}


async def exec_interact_scroll_mouse(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    timeout = node.policy.timeoutMs
    action = str(resolve_value(cfg.get("action", "scrollToBottomUntilIdle"), scope) or "scrollToBottomUntilIdle")
    preset = resolve_session_humanize_preset(session, resolve_value(cfg.get("humanize", "inherit"), scope))
    platform = resolve_effective_platform(session)

    if action == "scrollWindow":
        dx = int(resolve_value(cfg.get("deltaX", 0), scope) or 0)
        dy = int(resolve_value(cfg.get("deltaY", 800), scope) or 800)
        if preset != "off":
            await human_scroll(page, dx, dy, preset=preset, platform=platform)
        else:
            await page.evaluate("({ dx, dy }) => window.scrollBy(dx, dy)", {"dx": dx, "dy": dy})
        return {"scrollCount": 1, "reachedBottom": False}

    if action == "scrollElementIntoView":
        loc = await _get_locator(cfg.get("locator", {}), session, scope)
        if preset != "off":
            await human_scroll_to_locator(page, loc, timeout=timeout, preset=preset, platform=platform)
        else:
            await loc.scroll_into_view_if_needed(timeout=timeout)
        return {"scrollCount": 1, "reachedBottom": False}

    if action == "hover":
        loc = await _get_locator(cfg.get("locator", {}), session, scope)
        if preset != "off":
            await human_hover_locator(page, loc, timeout=timeout, preset=preset, platform=platform)
        else:
            await loc.hover(timeout=timeout)
        return {"scrollCount": 0, "reachedBottom": False}

    if action == "dragAndDrop":
        src = await _get_locator(cfg.get("locator", {}), session, scope)
        tgt = await _get_locator(cfg.get("targetLocator", {}), session, scope)
        if preset != "off":
            await human_drag_locator(page, src, tgt, timeout=timeout, preset=preset)
        else:
            await src.drag_to(tgt, timeout=timeout)
        return {"scrollCount": 0, "reachedBottom": False}

    # Default: scrollToBottomUntilIdle
    max_scrolls = max(1, int(resolve_value(cfg.get("maxScrolls", 5), scope) or 5))
    pause_ms = max(100, int(resolve_value(cfg.get("scrollPauseMs", 800), scope) or 800))
    scrolls = 0
    reached_bottom = False
    for _ in range(max_scrolls):
        prev_h = await page.evaluate("() => document.documentElement.scrollHeight || document.body.scrollHeight")
        if preset != "off":
            await human_scroll(page, 0.0, 760.0, preset=preset, platform=platform)
            scrolls += 1
            await silent_sleep(int(pause_ms * 0.78), int(pause_ms * 1.25))
        else:
            await page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight || document.body.scrollHeight)")
            scrolls += 1
            await asyncio.sleep(pause_ms / 1000.0)
        new_h = await page.evaluate("() => document.documentElement.scrollHeight || document.body.scrollHeight")
        if new_h <= prev_h:
            reached_bottom = True
            break

    return {"scrollCount": scrolls, "reachedBottom": reached_bottom}


async def exec_interact_dom_patch(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    action = str(resolve_value(cfg.get("action", "removeElements"), scope) or "removeElements")

    if action == "injectCss":
        css_text = str(resolve_value(cfg.get("cssText", ""), scope) or "")
        if css_text:
            await page.add_style_tag(content=css_text)
        return {"affectedCount": 1 if css_text else 0}

    loc = await _get_locator(cfg.get("locator", {}), session, scope, apply_nth=False)
    attr_name = str(resolve_value(cfg.get("attributeName", ""), scope) or "")
    attr_val = str(resolve_value(cfg.get("attributeValue", ""), scope) or "")

    if action == "removeElements":
        count = await loc.evaluate_all("els => { const n = els.length; els.forEach(e => e.remove()); return n; }")
        return {"affectedCount": count}

    if action == "setAttribute":
        count = await loc.evaluate_all(
            "(els, arg) => { els.forEach(e => e.setAttribute(arg.k, arg.v)); return els.length; }",
            {"k": attr_name, "v": attr_val},
        )
        return {"affectedCount": count}

    if action == "removeAttribute":
        count = await loc.evaluate_all(
            "(els, key) => { els.forEach(e => e.removeAttribute(key)); return els.length; }",
            attr_name,
        )
        return {"affectedCount": count}

    return {"affectedCount": 0}
