"""SmartLocator compiler and live visual highlight / sample inspector."""

from __future__ import annotations

import base64
from typing import Any
from playwright.async_api import FrameLocator, Locator, Page

from geefox_actuator.models.events import LocatorTestResult
from geefox_actuator.models.ir import SmartLocator


def _apply_strategy(
    root: Page | FrameLocator | Locator,
    strategy: str,
    selector: str,
    role_name: str = "",
    exact: bool = False,
) -> Locator:
    if not selector:
        raise ValueError("SmartLocator selector cannot be empty.")

    if strategy == "xpath":
        prefix = "" if selector.startswith("xpath=") else "xpath="
        return root.locator(f"{prefix}{selector}")
    if strategy == "text":
        return root.get_by_text(selector, exact=exact)
    if strategy == "role":
        kwargs: dict[str, Any] = {"exact": exact}
        if role_name:
            kwargs["name"] = role_name
        return root.get_by_role(selector, **kwargs)  # type: ignore[arg-type]
    if strategy == "label":
        return root.get_by_label(selector, exact=exact)
    if strategy == "placeholder":
        return root.get_by_placeholder(selector, exact=exact)
    if strategy == "testId":
        return root.get_by_test_id(selector)
    return root.locator(selector)


def _apply_filters(
    loc: Locator,
    root: Page | FrameLocator | Locator,
    spec: SmartLocator,
) -> Locator:
    if spec.hasText:
        loc = loc.filter(has_text=spec.hasText)
    if spec.hasSelector:
        loc = loc.filter(has=root.locator(spec.hasSelector))
    if spec.visibleOnly:
        loc = loc.filter(visible=True)
    return loc


def _apply_nth(loc: Locator, spec: SmartLocator) -> Locator:
    if spec.nth == "first":
        return loc.first
    if spec.nth == "last":
        return loc.last
    if spec.nth == "index":
        return loc.nth(max(0, spec.index))
    return loc


def _resolve_root(
    page: Page,
    spec: SmartLocator,
    loop_element: Locator | None = None,
) -> Page | FrameLocator | Locator:
    if spec.withinScope == "loopElement" and loop_element is not None:
        return loop_element

    current: Page | FrameLocator = page
    for frame_sel in spec.frameChain:
        if frame_sel.strip():
            current = current.frame_locator(frame_sel.strip())
    return current


async def resolve_smart_locator(
    page: Page,
    raw_spec: SmartLocator | dict[str, Any],
    loop_element: Locator | None = None,
    apply_nth: bool = True,
) -> tuple[Locator, int | None]:
    """Resolve a SmartLocator into a live Playwright Locator.

    Automatically probes fallback selectors when the primary matches 0 elements
    and fallbacks are configured. Returns (locator, used_fallback_index).
    """
    spec = raw_spec if isinstance(raw_spec, SmartLocator) else SmartLocator.model_validate(raw_spec)
    root = _resolve_root(page, spec, loop_element=loop_element)

    primary = _apply_strategy(root, spec.strategy, spec.selector, spec.roleName, spec.exact)
    primary = _apply_filters(primary, root, spec)

    if spec.fallbacks:
        try:
            if await primary.count() > 0:
                return (_apply_nth(primary, spec) if apply_nth else primary, None)
        except Exception:
            pass

        for idx, fb in enumerate(spec.fallbacks):
            if not fb.selector:
                continue
            cand = _apply_strategy(root, fb.strategy, fb.selector, fb.roleName, fb.exact)
            cand = _apply_filters(cand, root, spec)
            try:
                if await cand.count() > 0:
                    return (_apply_nth(cand, spec) if apply_nth else cand, idx)
            except Exception:
                continue

    return (_apply_nth(primary, spec) if apply_nth else primary, None)


def summarize_locator(raw_spec: SmartLocator | dict[str, Any]) -> str:
    spec = raw_spec if isinstance(raw_spec, SmartLocator) else SmartLocator.model_validate(raw_spec)
    parts: list[str] = []
    if spec.frameChain:
        parts.append(" -> ".join(f"iframe[{f}]" for f in spec.frameChain))
    if spec.withinScope == "loopElement":
        parts.append("$loopEl")
    head = f"{spec.strategy}:{spec.selector}"
    if spec.strategy == "role" and spec.roleName:
        head += f"[name={spec.roleName!r}]"
    parts.append(head)
    if spec.hasText:
        parts.append(f"hasText={spec.hasText!r}")
    if spec.nth != "all":
        parts.append(f"({spec.nth}{f'={spec.index}' if spec.nth == 'index' else ''})")
    return " ▸ ".join(parts)


async def test_and_highlight_locator(
    page: Page,
    raw_spec: SmartLocator | dict[str, Any],
    max_samples: int = 5,
    capture_screenshot: bool = True,
) -> LocatorTestResult:
    """Test a SmartLocator on a live page, temporarily highlight matches, and return samples."""
    try:
        spec = raw_spec if isinstance(raw_spec, SmartLocator) else SmartLocator.model_validate(raw_spec)
        raw_loc, fb_idx = await resolve_smart_locator(page, spec, apply_nth=False)
        total = await raw_loc.count()

        samples: list[dict[str, Any]] = []
        limit = min(total, max_samples)
        for i in range(limit):
            el = raw_loc.nth(i)
            info = await el.evaluate(
                """(node, idx) => {
                    const htmlPreview = (node.outerHTML || '').replace(/\\s+/g, ' ').slice(0, 260);
                    const dataAttrs = {};
                    let dataCount = 0;
                    for (const attr of Array.from(node.attributes || [])) {
                        if (attr.name.startsWith('data-') && !attr.name.startsWith('data-geefox-')) {
                            dataAttrs[attr.name] = String(attr.value || '').slice(0, 100);
                            dataCount++;
                            if (dataCount >= 6) break;
                        }
                    }
                    const prevOutline = node.style.outline;
                    const prevBg = node.style.backgroundColor;
                    node.setAttribute('data-geefox-hl', String(idx + 1));
                    node.dataset.geefoxPrevOutline = prevOutline || '';
                    node.dataset.geefoxPrevBg = prevBg || '';
                    node.style.outline = '2px solid #2563eb';
                    node.style.backgroundColor = 'rgba(37, 99, 235, 0.10)';
                    const a = node.tagName === 'A' ? node : node.querySelector('a[href]');
                    const imgEl = node.matches('img, video, source, audio') ? node : node.querySelector('img[src], img[data-src]');
                    const srcVal = (
                        node.getAttribute('src')
                        || node.getAttribute('data-src')
                        || (imgEl ? (imgEl.currentSrc || imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || '') : '')
                    );
                    return {
                        index: idx,
                        tag: node.tagName.toLowerCase(),
                        text: (node.innerText || node.textContent || '').trim().slice(0, 160),
                        href: a ? a.href : '',
                        src: String(srcVal || '').slice(0, 240),
                        ariaLabel: (node.getAttribute('aria-label') || '').slice(0, 120),
                        title: (node.getAttribute('title') || '').slice(0, 120),
                        classes: typeof node.className === 'string' ? node.className : '',
                        dataAttrs,
                        htmlPreview
                    };
                }""",
                i,
            )
            samples.append(info)

        shot_b64: str | None = None
        if capture_screenshot and not page.is_closed():
            if total > 0:
                try:
                    await raw_loc.first.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
            raw_bytes = await page.screenshot(type="jpeg", quality=75, animations="disabled", scale="css")
            shot_b64 = base64.b64encode(raw_bytes).decode("ascii")

        # Restore element styles cleanly
        if limit > 0 and not page.is_closed():
            await page.evaluate(
                """() => {
                    document.querySelectorAll('[data-geefox-hl]').forEach(node => {
                        node.style.outline = node.dataset.geefoxPrevOutline || '';
                        node.style.backgroundColor = node.dataset.geefoxPrevBg || '';
                        node.removeAttribute('data-geefox-hl');
                        delete node.dataset.geefoxPrevOutline;
                        delete node.dataset.geefoxPrevBg;
                    });
                }"""
            )

        return LocatorTestResult(
            matchedCount=total,
            usedFallbackIndex=fb_idx,
            resolvedSelectorSummary=summarize_locator(spec),
            samples=samples,
            screenshotBase64=shot_b64,
        )
    except Exception as exc:
        return LocatorTestResult(
            matchedCount=0,
            resolvedSelectorSummary=str(raw_spec),
            error=str(exc),
        )
