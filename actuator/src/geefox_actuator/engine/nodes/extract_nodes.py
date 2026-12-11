"""Executors for Category 4: Data Extraction (`extract.structured`, `extract.scalar`, `extract.api_tap`, `extract.media`)."""

from __future__ import annotations

import base64
import json
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
import jmespath
from playwright.async_api import FrameLocator, Locator, Page

from geefox_actuator.browser.locator import resolve_smart_locator
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.resolver import resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


async def exec_extract_element_info(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    locator, _ = await resolve_smart_locator(
        page, resolve_value(cfg.get("locator", {}), scope), loop_element=scope.loop_element
    )
    inspect = resolve_value(cfg.get("inspect", "boundingBox"), scope)
    timeout = node.policy.timeoutMs
    if inspect == "boundingBox":
        value = await locator.bounding_box(timeout=timeout)
    elif inspect == "ariaSnapshot":
        value = await locator.aria_snapshot(timeout=timeout)
    elif inspect == "computedStyle":
        prop = str(resolve_value(cfg.get("property", ""), scope) or "").strip()
        if not prop:
            raise ValueError("读取计算样式时需要填写 CSS 属性名。")
        value = await locator.evaluate(
            "(element, prop) => getComputedStyle(element).getPropertyValue(prop).trim()",
            prop,
            timeout=timeout,
        )
    else:
        raise ValueError(f"未知的元素检查方式: {inspect!r}")
    return {"format": inspect, "value": value}


async def exec_extract_table(
    node: GFlowNode, session: BrowserSession, scope: ExecutionScope
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    locator, _ = await resolve_smart_locator(
        page, resolve_value(cfg.get("locator", {"selector": "table"}), scope), loop_element=scope.loop_element
    )
    limit = int(resolve_value(cfg.get("limit", 100), scope))
    mode = resolve_value(cfg.get("header", "auto"), scope)
    if not 1 <= limit <= 5000 or mode not in ("auto", "firstRow", "none"):
        raise ValueError("请指定有效的表头来源和 1–5000 行的提取上限。")

    return await locator.evaluate(
        r"""(table, { limit, mode }) => {
            if (table.tagName !== 'TABLE') throw new Error('定位器必须指向 HTML table 元素。');
            const rows = Array.from(table.rows).filter(row => row.parentElement?.tagName !== 'TFOOT');
            const first = rows[0];
            const headerCount = mode === 'none' || !first ? 0
                : mode === 'firstRow' ? 1
                : table.tHead?.rows.length ||
                  (first.cells.length && Array.from(first.cells).every(cell => cell.tagName === 'TH' && cell.scope !== 'row') ? 1 : 0);
            const spans = new Map();
            let group = null;

            // Expand merged cells into their logical columns, within each row group.
            const grid = rows.slice(0, headerCount + limit).map(row => {
                if (row.parentElement !== group) {
                    spans.clear();
                    group = row.parentElement;
                }
                const cells = [];
                for (const [column, span] of spans) {
                    cells[column] = span.text;
                    if (--span.remaining === 0) spans.delete(column);
                }
                let column = 0;
                for (const cell of row.cells) {
                    const text = cell.innerText.replace(/\s+/g, ' ').trim();
                    for (let i = 0; i < cell.colSpan; i++) {
                        while (cells[column] !== undefined) column++;
                        cells[column] = text;
                        if (cell.rowSpan !== 1) {
                            spans.set(column, { text, remaining: cell.rowSpan === 0 ? Infinity : cell.rowSpan - 1 });
                        }
                        column++;
                    }
                }
                return cells;
            });

            const headers = grid.slice(0, headerCount).reverse();
            const width = grid.reduce((max, row) => Math.max(max, row.length), 0);
            const used = new Set();
            const columns = Array.from({ length: width }, (_, index) => {
                const name = headers.find(row => row[index])?.[index] || 'column_' + (index + 1);
                let column = name;
                for (let n = 2; used.has(column); n++) column = name + '_' + n;
                used.add(column);
                return column;
            });
            const items = grid.slice(headerCount).map(row =>
                Object.fromEntries(columns.map((key, index) => [key, row[index] ?? '']))
            );
            return { columns, items, count: items.length };
        }""",
        {"limit": limit, "mode": mode},
        timeout=node.policy.timeoutMs,
    )


def _apply_transforms(val: Any, transforms: list[Any], base_url: str = "") -> Any:
    if val is None:
        return None
    if isinstance(val, list):
        return [_apply_transforms(item, transforms, base_url=base_url) for item in val]

    cur: Any = val
    for t in transforms or []:
        if cur is None:
            break
        if t == "trim" and isinstance(cur, str):
            cur = cur.strip()
        elif t == "collapseWhitespace" and isinstance(cur, str):
            cur = re.sub(r"\s+", " ", cur).strip()
        elif t == "toNumber":
            m = re.search(r"-?\d+(?:\.\d+)?", str(cur).replace(",", ""))
            cur = float(m.group(0)) if m else 0.0
        elif t == "toInt":
            m = re.search(r"-?\d+", str(cur).replace(",", ""))
            cur = int(m.group(0)) if m else 0
        elif t == "parseJson" and isinstance(cur, str):
            try:
                cur = json.loads(cur)
            except Exception:
                pass
        elif isinstance(t, dict) and t.get("regex") and isinstance(cur, str):
            m = re.search(str(t["regex"]), cur)
            grp = int(t.get("group", 0))
            if m:
                try:
                    cur = m.group(grp)
                except IndexError:
                    cur = m.group(0)
            else:
                cur = ""
    return cur


async def _extract_one_field_from_root(
    root: Page | Locator | FrameLocator,
    field_spec: dict[str, Any],
    base_url: str,
) -> Any:
    selector = str(field_spec.get("selector") or "").strip()
    strategy = str(field_spec.get("strategy") or "css")
    source = str(field_spec.get("source") or "innerText")
    attr_name = str(field_spec.get("attribute") or ("href" if source == "resolvedUrl" else ""))
    multiple = bool(field_spec.get("multiple", False))
    default_val = field_spec.get("defaultValue", [] if multiple else "")
    transforms = field_spec.get("transforms") or ["trim"]
    if isinstance(root, Page):
        for frame_selector in field_spec.get("frameChain") or []:
            root = root.frame_locator(frame_selector)

    # A point-picked field may refer to the list item itself in either strategy.
    if isinstance(root, Locator) and (selector in ("", ":scope", "self") or (
        strategy == "xpath" and selector in (".", "xpath=.")
    )):
        target_loc = root
        is_self = True
    else:
        if not selector:
            return default_val
        is_self = False
        if strategy == "xpath":
            prefix = "" if selector.startswith("xpath=") else "xpath="
            target_loc = root.locator(f"{prefix}{selector}")
        elif strategy == "text":
            target_loc = root.get_by_text(selector)
        else:
            target_loc = root.locator(selector)

    async def _read_single(el: Locator) -> Any:
        if source == "textContent":
            return await el.text_content()
        if source == "innerHTML":
            return await el.inner_html()
        if source == "outerHTML":
            return await el.evaluate("n => n.outerHTML")
        if source == "inputValue":
            return await el.input_value()
        if source == "attribute":
            return await el.get_attribute(attr_name or "href")
        if source == "resolvedUrl":
            raw_href = await el.get_attribute(attr_name or "href")
            if not raw_href:
                return ""
            return urljoin(await el.evaluate("node => node.baseURI") or base_url, raw_href.strip())
        return await el.inner_text()

    try:
        if multiple and not is_self:
            cnt = await target_loc.count()
            if cnt == 0:
                return default_val
            vals = [await _read_single(target_loc.nth(i)) for i in range(cnt)]
            return _apply_transforms(vals, transforms, base_url=base_url)

        if not is_self and await target_loc.count() == 0:
            return default_val

        el = target_loc if is_self else target_loc.first
        raw_val = await _read_single(el)
        if raw_val is None:
            return default_val
        return _apply_transforms(raw_val, transforms, base_url=base_url)
    except Exception:
        return default_val


async def exec_extract_structured(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    preview_limit: int | None = None,
) -> Any:
    page = await session.ensure_started()
    cfg = node.config
    mode = str(resolve_value(cfg.get("mode", "list"), scope) or "list")
    fields_cfg = resolve_value(cfg.get("fields", []), scope) or []
    base_url = page.url

    if mode == "single":
        root: Page | Locator = scope.loop_element if scope.loop_element is not None else page
        record: dict[str, Any] = {}
        for f in fields_cfg:
            fname = str(f.get("name") or "").strip()
            if not fname:
                continue
            field_root = page if f.get("scope") == "page" else root
            record[fname] = await _extract_one_field_from_root(field_root, f, base_url=base_url)
        return record

    # mode == "list"
    container_spec = resolve_value(cfg.get("containerLocator", {}), scope)
    cards_loc, _ = await resolve_smart_locator(
        page,
        container_spec,
        loop_element=scope.loop_element,
        apply_nth=False,
    )
    total_cards = await cards_loc.count()
    limit = int(resolve_value(cfg.get("limit", 0), scope) or 0)
    count_to_read = min(total_cards, limit) if limit > 0 else total_cards
    if preview_limit is not None:
        count_to_read = min(count_to_read, preview_limit)
    skip_empty = bool(resolve_value(cfg.get("skipEmptyRows", True), scope))

    items: list[dict[str, Any]] = []
    for i in range(count_to_read):
        card = cards_loc.nth(i)
        row: dict[str, Any] = {}
        for f in fields_cfg:
            fname = str(f.get("name") or "").strip()
            if not fname:
                continue
            row[fname] = await _extract_one_field_from_root(card, f, base_url=base_url)
        if skip_empty and row and all(v in ("", None, []) for v in row.values()):
            continue
        items.append(row)

    return {
        "items": items,
        "count": len(items),
    }


async def exec_extract_scalar(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> Any:
    page = await session.ensure_started()
    cfg = node.config
    timeout = node.policy.timeoutMs
    target = str(resolve_value(cfg.get("target", "text"), scope) or "text")
    multiple = bool(resolve_value(cfg.get("multiple", False), scope))
    trim = bool(resolve_value(cfg.get("trim", True), scope))
    outer_html = bool(resolve_value(cfg.get("outerHtml", False), scope))
    attr_name = str(resolve_value(cfg.get("attributeName", "href"), scope) or "href")
    storage_key = str(resolve_value(cfg.get("storageKey", ""), scope) or "")

    if target == "pageUrl":
        return page.url
    if target == "pageTitle":
        return await page.title()
    if target == "cookies":
        return await page.context.cookies()
    if target in ("localStorage", "sessionStorage"):
        store_obj = "localStorage" if target == "localStorage" else "sessionStorage"
        if storage_key:
            return await page.evaluate(
                f"k => window.{store_obj}.getItem(k)",
                storage_key,
            )
        return await page.evaluate(f"() => Object.assign({{}}, window.{store_obj})")

    raw_loc_spec = resolve_value(cfg.get("locator", {}), scope)
    if target == "html" and not str(raw_loc_spec.get("selector") or "").strip():
        return await page.content()

    loc_all, _ = await resolve_smart_locator(
        page,
        raw_loc_spec,
        loop_element=scope.loop_element,
        apply_nth=False,
    )

    if target == "count":
        return await loc_all.count()
    if target == "isVisible":
        try:
            return (await loc_all.count()) > 0 and await loc_all.first.is_visible()
        except Exception:
            return False

    loc_single, _ = await resolve_smart_locator(
        page,
        raw_loc_spec,
        loop_element=scope.loop_element,
        apply_nth=True,
    )

    if target == "inputValue":
        return await loc_single.input_value(timeout=timeout)

    async def _one(el: Locator) -> Any:
        if target == "attribute":
            return await el.get_attribute(attr_name, timeout=timeout)
        if target == "resolvedUrl":
            raw = await el.get_attribute(attr_name or "href", timeout=timeout)
            return urljoin(page.url, raw.strip()) if raw else ""
        if target == "html":
            return await el.evaluate("n => n.outerHTML") if outer_html else await el.inner_html(timeout=timeout)
        txt = await el.inner_text(timeout=timeout)
        return txt.strip() if trim else txt

    if multiple:
        n = await loc_all.count()
        return [await _one(loc_all.nth(i)) for i in range(n)]

    return await _one(loc_single)


async def exec_extract_api_tap(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> Any:
    cfg = node.config
    tap_name = str(resolve_value(cfg.get("tapName", ""), scope) or "").strip()
    consume_mode = str(resolve_value(cfg.get("consumeMode", "latest"), scope) or "latest")
    wait_ms = int(resolve_value(cfg.get("waitTimeoutMs", 5000), scope) or 5000)
    jmes_expr = str(resolve_value(cfg.get("jmespath", ""), scope) or "").strip()

    tap = session.network_taps.get(tap_name)
    if tap is None:
        raise ValueError(f"Network tap '{tap_name}' is not registered. Place a 'page.network_tap' node upstream.")

    payload = await tap.read(mode=consume_mode, wait_timeout_ms=wait_ms)
    if jmes_expr and payload is not None:
        return jmespath.search(jmes_expr, payload)
    return payload


async def exec_extract_media(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    page = await session.ensure_started()
    cfg = node.config
    timeout = node.policy.timeoutMs
    media_type = str(resolve_value(cfg.get("mediaType", "screenshot"), scope) or "screenshot")
    hint = str(resolve_value(cfg.get("filenameHint", ""), scope) or node.slug).strip()

    if media_type == "screenshot":
        fmt = str(resolve_value(cfg.get("imageFormat", "png"), scope) or "png")
        full_page = bool(resolve_value(cfg.get("fullPage", false_val := False), scope))
        quality = int(resolve_value(cfg.get("quality", 85), scope) or 85)
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        has_sel = bool(str(loc_spec.get("selector") or "").strip())

        shot_kwargs: dict[str, Any] = {"type": fmt, "animations": "disabled", "timeout": timeout}
        if fmt == "jpeg":
            shot_kwargs["quality"] = max(1, min(100, quality))

        if has_sel:
            loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
            raw_bytes = await loc.screenshot(**shot_kwargs)
        else:
            raw_bytes = await page.screenshot(full_page=full_page, **shot_kwargs)

        return session.artifacts.save_bytes(raw_bytes, f"{hint}.{fmt}")

    if media_type == "pdf":
        pdf_fmt = str(resolve_value(cfg.get("pdfFormat", "A4"), scope) or "A4")
        pdf_bytes = await page.pdf(format=pdf_fmt, print_background=True)
        return session.artifacts.save_bytes(pdf_bytes, f"{hint}.pdf", mime_type="application/pdf")

    if media_type == "downloadByClick":
        loc_spec = resolve_value(cfg.get("locator", {}), scope)
        loc, _ = await resolve_smart_locator(page, loc_spec, loop_element=scope.loop_element)
        async with page.expect_download(timeout=timeout) as dl_info:
            await loc.click(timeout=timeout)
        download = await dl_info.value
        suggested = download.suggested_filename or f"{hint}.bin"
        tmp_file = Path(tempfile.gettempdir()) / f"geefox_{uuid.uuid4().hex}_{suggested}"
        try:
            await download.save_as(str(tmp_file))
            return session.artifacts.save_bytes(tmp_file.read_bytes(), suggested)
        finally:
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)

    # downloadByUrl
    url = str(resolve_value(cfg.get("url", ""), scope) or "").strip()
    if not url:
        raise ValueError("extract.media (downloadByUrl) requires 'url'.")
    full_url = urljoin(page.url, url)
    use_fetch = bool(resolve_value(cfg.get("useBrowserFetch", False), scope))

    if use_fetch:
        b64_data = await page.evaluate(
            """async (targetUrl) => {
                const resp = await fetch(targetUrl, { credentials: 'include' });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                const blob = await resp.blob();
                return await new Promise((resolve, reject) => {
                    const r = new FileReader();
                    r.onloadend = () => resolve(String(r.result).split(',')[1] || '');
                    r.onerror = reject;
                    r.readAsDataURL(blob);
                });
            }""",
            full_url,
        )
        raw_bytes = base64.b64decode(b64_data)
    else:
        resp = await page.context.request.get(full_url, timeout=timeout)
        if not resp.ok:
            raise RuntimeError(f"Download failed with HTTP {resp.status} for {full_url}")
        raw_bytes = await resp.body()

    url_name = Path(full_url.split("?")[0]).name or f"{hint}.bin"
    return session.artifacts.save_bytes(raw_bytes, url_name)
