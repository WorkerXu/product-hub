"""Live Rendered DOM Distiller & Point-to-Selector Inspector.

Runs directly inside Playwright's live Chromium rendering context (`page.evaluate`)
using computed styles, bounding boxes, and structural sibling clustering — never static curl!
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit
from playwright.async_api import Error as PlaywrightError, Frame, Page


_DOM_DISTILLER_JS = r"""
() => {
  const isHashLike = (cls) => {
    if (!cls || cls.length < 2) return true;
    if (/^(css|sc|jsx|svelte|tw)-[a-z0-9_-]+$/i.test(cls)) return true;
    if (/^_[a-f0-9]{5,}$/i.test(cls)) return true;
    if (/[0-9].*[0-9].*[0-9]/.test(cls) && cls.length > 10) return true;
    if (/^(hover:|focus:|sm:|md:|lg:|xl:|dark:|flex|grid|block|inline|hidden|relative|absolute|p-|px-|py-|m-|mx-|my-|text-|bg-|border-|rounded|w-|h-|gap-)/.test(cls)) return true;
    return false;
  };

  const stableClasses = (el) => {
    if (!el || !el.classList) return [];
    return Array.from(el.classList).filter(c => !isHashLike(c)).slice(0, 2);
  };

  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 2 && rect.height > 2;
  };

  const buildSelector = (el, rootStop = document.body) => {
    if (!el || el === document.body || el === document.documentElement) return 'body';
    if (el.id && !/[0-9]{4,}/.test(el.id)) {
      return '#' + CSS.escape(el.id);
    }
    for (const attr of ['data-testid', 'data-test', 'data-qa', 'itemprop', 'role']) {
      const val = el.getAttribute(attr);
      if (val && val.length < 48) {
        const candidate = `${el.tagName.toLowerCase()}[${attr}="${CSS.escape(val)}"]`;
        if ((rootStop || document).querySelectorAll(candidate).length === 1) return candidate;
      }
    }

    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur !== rootStop && cur !== document.body && depth < 4) {
      let seg = cur.tagName.toLowerCase();
      if (cur.id && !/[0-9]{4,}/.test(cur.id)) {
        seg = '#' + CSS.escape(cur.id);
        parts.unshift(seg);
        break;
      }
      const cls = stableClasses(cur);
      if (cls.length > 0) {
        seg += '.' + cls.map(c => CSS.escape(c)).join('.');
      }
      parts.unshift(seg);
      const joined = parts.join(' > ');
      try {
        if (rootStop && rootStop.querySelectorAll(joined).length === 1) {
          return joined;
        }
      } catch (e) {}
      cur = cur.parentElement;
      depth++;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  };

  const buildListSelector = (parent, sampleTag, sharedClass) => {
    const parentSel = buildSelector(parent, document.body);
    let itemSeg = sampleTag.toLowerCase();
    if (sharedClass) itemSeg += '.' + CSS.escape(sharedClass);
    const full = parentSel === 'body' ? itemSeg : `${parentSel} > ${itemSeg}`;
    try {
      const matched = document.querySelectorAll(full).length;
      if (matched >= 3) return full;
    } catch (e) {}
    return `${parentSel} ${itemSeg}`;
  };

  // 1. Detect blocking modals / cookie banners via computed position & z-index
  const overlays = [];
  const vw = window.innerWidth || 1440;
  const vh = window.innerHeight || 900;
  document.querySelectorAll('div, section, aside, dialog').forEach(el => {
    if (!isVisible(el)) return;
    const style = window.getComputedStyle(el);
    const z = parseInt(style.zIndex || '0', 10);
    if ((style.position === 'fixed' || style.position === 'sticky' || el.tagName === 'DIALOG') && z >= 50) {
      const rect = el.getBoundingClientRect();
      if (rect.width * rect.height > vw * vh * 0.12) {
        const closeBtn = el.querySelector('button[aria-label*="close" i], button[class*="close" i], .close, [data-dismiss]');
        overlays.push({
          selector: buildSelector(el),
          closeButtonSelector: closeBtn ? buildSelector(closeBtn) : '',
          textSnippet: (el.innerText || '').trim().slice(0, 100),
          zIndex: z
        });
      }
    }
  });

  // 2. Discover repeating card / list structures
  const collections = [];
  const seenSelectors = new Set();
  const parents = document.querySelectorAll('ul, ol, tbody, main, section, div');
  parents.forEach(parent => {
    if (!isVisible(parent)) return;
    const children = Array.from(parent.children).filter(c =>
      isVisible(c) && !['SCRIPT', 'STYLE', 'SVG', 'NAV', 'HEADER', 'FOOTER'].includes(c.tagName)
    );
    if (children.length < 3) return;

    // Group children by tag + primary semantic class
    const groups = new Map();
    children.forEach(ch => {
      const cls = stableClasses(ch)[0] || '';
      const key = `${ch.tagName}|${cls}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(ch);
    });

    groups.forEach((items, key) => {
      if (items.length < 3) return;
      const [tag, sharedCls] = key.split('|');
      const withText = items.filter(it => (it.innerText || '').trim().length >= 8);
      if (withText.length < 3) return;

      const containerSelector = buildListSelector(parent, tag, sharedCls);
      if (seenSelectors.has(containerSelector)) return;
      seenSelectors.add(containerSelector);

      const sampleCard = withText[0];
      const rect = sampleCard.getBoundingClientRect();
      if (rect.height < 16 || rect.width < 120) return;

      // Infer relative child fields inside the card
      const candidateFields = [];
      const headingOrLink = sampleCard.querySelector('h1 a, h2 a, h3 a, h4 a, a[title], h1, h2, h3, h4, a[href]');
      if (headingOrLink) {
        const relSel = buildSelector(headingOrLink, sampleCard);
        candidateFields.push({
          suggestedName: 'title',
          relativeSelector: relSel,
          source: 'innerText',
          sample: (headingOrLink.innerText || '').trim().slice(0, 100)
        });
      }
      const primaryLink = sampleCard.tagName === 'A' ? sampleCard : sampleCard.querySelector('h1 a[href], h2 a[href], h3 a[href], a[href]');
      if (primaryLink && primaryLink.getAttribute('href')) {
        const relSel = primaryLink === sampleCard ? ':scope' : buildSelector(primaryLink, sampleCard);
        candidateFields.push({
          suggestedName: 'url',
          relativeSelector: relSel,
          source: 'resolvedUrl',
          attribute: 'href',
          sample: primaryLink.href
        });
      }
      const timeEl = sampleCard.querySelector('time, [datetime], [class*="time" i], [class*="date" i], .age');
      if (timeEl) {
        candidateFields.push({
          suggestedName: 'publishedAt',
          relativeSelector: buildSelector(timeEl, sampleCard),
          source: 'innerText',
          sample: (timeEl.innerText || timeEl.getAttribute('datetime') || '').trim().slice(0, 60)
        });
      }
      const summaryEl = sampleCard.querySelector('p, [class*="desc" i], [class*="summary" i], [class*="excerpt" i]');
      if (summaryEl && (summaryEl.innerText || '').trim().length > 15) {
        candidateFields.push({
          suggestedName: 'summary',
          relativeSelector: buildSelector(summaryEl, sampleCard),
          source: 'innerText',
          sample: (summaryEl.innerText || '').trim().slice(0, 120)
        });
      }

      const score = Math.min(items.length, 50) * (candidateFields.length + 1) * (sharedCls ? 1.4 : 1.0);
      collections.push({
        containerSelector,
        itemCount: document.querySelectorAll(containerSelector).length || items.length,
        cardTag: tag.toLowerCase(),
        score: Math.round(score * 10) / 10,
        candidateFields,
        sampleRows: withText.slice(0, 3).map(row => ({
          text: (row.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 160),
          link: (row.querySelector('a[href]') || {}).href || ''
        }))
      });
    });
  });

  collections.sort((a, b) => b.score - a.score);

  // 3. Detect pagination / load-more controls
  const paginationControls = [];
  const nextRegex = /^(下一页|下页|next|next\s*page|more|load\s*more|加载更多|查看更多|›|»|→)$/i;
  document.querySelectorAll('a, button, [role="button"]').forEach(el => {
    if (!isVisible(el)) return;
    const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
    const rel = (el.getAttribute('rel') || '').toLowerCase();
    const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
    if (rel === 'next' || nextRegex.test(text) || /(^|\b)(next|morelink|load-more|pager-next)(\b|$)/.test(cls)) {
      const disabled = el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || cls.includes('disabled');
      paginationControls.push({
        selector: buildSelector(el),
        text: text.slice(0, 40),
        tag: el.tagName.toLowerCase(),
        href: el.href || '',
        isDisabled: disabled
      });
    }
  });

  // 4. Detail / Article landmarks
  const h1 = document.querySelector('h1');
  const articleCandidates = Array.from(document.querySelectorAll('article, main, [role="main"], .article-content, .post-content, .content, #content'))
    .filter(isVisible)
    .map(el => ({
      selector: buildSelector(el),
      textLength: (el.innerText || '').trim().length,
      preview: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 180)
    }))
    .sort((a, b) => b.textLength - a.textLength)
    .slice(0, 3);

  // 5. Interactive search/filter inputs
  const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]), textarea, select'))
    .filter(isVisible)
    .slice(0, 10)
    .map(el => ({
      selector: buildSelector(el),
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      name: el.getAttribute('name') || '',
      placeholder: el.getAttribute('placeholder') || ''
    }));

  const iframes = Array.from(document.querySelectorAll('iframe'))
    .filter(isVisible)
    .map(f => ({
      selector: buildSelector(f),
      src: f.src || ''
    }));

  return {
    url: window.location.href,
    title: document.title,
    viewport: { width: vw, height: vh, scrollHeight: document.documentElement.scrollHeight },
    repeatingCollections: collections.slice(0, 6),
    paginationControls: paginationControls.slice(0, 6),
    detailLandmarks: {
      h1Selector: h1 && isVisible(h1) ? buildSelector(h1) : '',
      h1Text: h1 ? (h1.innerText || '').trim().slice(0, 120) : '',
      mainContainers: articleCandidates
    },
    interactiveInputs: inputs,
    overlays: overlays.slice(0, 4),
    iframes
  };
}
"""


_POINT_PICKER_JS = r"""
({ x, y, includeAttributes, collection, discover, relativeTo, relativeStrategy, navigation = [] }) => {
  let el = document.elementFromPoint(x, y);
  for (const step of navigation) {
    el = step === 'parent' ? el?.parentElement : el?.children[step];
    if (!el) return null;
  }
  if (!el) return null;

  const isHashLike = (cls) => /^(css|sc|jsx|tw)-|^_[a-f0-9]{5,}|^(hover:|focus:|flex|grid|p-|m-|text-|bg-)/.test(cls);
  const stableClasses = (node) => Array.from(node.classList || []).filter(c => !isHashLike(c)).slice(0, 2);

  const buildCss = (node) => {
    const tag = CSS.escape(node.localName);
    const unique = (selector) => {
      const found = document.querySelectorAll(selector);
      return found.length === 1 && found[0] === node;
    };
    if (node.id && !/[0-9]{4,}/.test(node.id)) {
      const id = '#' + CSS.escape(node.id);
      if (unique(id)) return id;
    }
    for (const attr of ['data-testid', 'data-test', 'name', 'aria-label']) {
      const val = node.getAttribute(attr);
      if (!val || val.length >= 64) continue;
      const candidate = `${tag}[${attr}="${CSS.escape(val)}"]`;
      if (unique(candidate)) return candidate;
    }
    const segs = [];
    let cur = node;
    while (cur) {
      const type = CSS.escape(cur.localName);
      const id = cur.id && !/[0-9]{4,}/.test(cur.id) ? '#' + CSS.escape(cur.id) : '';
      const cls = stableClasses(cur);
      const segment = id || type + (cls.length ? '.' + cls.map(c => CSS.escape(c)).join('.') : '');
      const candidate = [segment, ...segs].join(' > ');
      if (unique(candidate)) return candidate;
      const siblings = Array.from(cur.parentElement?.children || []).filter(sibling => sibling.localName === cur.localName);
      const indexed = siblings.length < 2 ? type : `${type}:nth-of-type(${siblings.indexOf(cur) + 1})`;
      const indexedCandidate = [indexed, ...segs].join(' > ');
      if (unique(indexedCandidate)) return indexedCandidate;
      segs.unshift(indexed);
      cur = cur.parentElement;
    }
    return segs.join(' > ');
  };

  const segmentFor = (node) => CSS.escape(node.localName);
  const withClasses = (node) => [segmentFor(node), ...stableClasses(node).map(c => CSS.escape(c))].join('.');
  const relativeSelector = (root, node, accept = () => true) => {
    if (root === node) return ':scope';
    const path = [];
    for (let current = node; current && current !== root; current = current.parentElement) {
      for (const segment of new Set([withClasses(current), segmentFor(current)])) {
        const candidate = [segment, ...path].join(' > ');
        const matching = root.querySelectorAll(candidate);
        if (matching.length === 1 && matching[0] === node && accept(candidate)) return candidate;
      }
      const siblings = [...current.parentElement.children];
      const selector = withClasses(current);
      const matching = siblings.filter(sibling => sibling.matches(selector));
      path.unshift(matching.length === 1 ? selector : `${selector}:nth-child(${siblings.indexOf(current) + 1})`);
    }
    const explicit = `:scope > ${path.join(' > ')}`;
    return accept(explicit) ? explicit : null;
  };

  const xpathLiteral = value => {
    if (!value.includes("'")) return `'${value}'`;
    if (!value.includes('"')) return `"${value}"`;
    return `concat(${value.split("'").map(part => `'${part}'`).join(`, "'", `)})`;
  };
  const xpathNodes = (selector, root = document) => {
    const result = document.evaluate(selector, root, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE);
    return Array.from({length: result.snapshotLength}, (_, i) => result.snapshotItem(i));
  };
  const xpathTag = node => node.namespaceURI === 'http://www.w3.org/1999/xhtml' && /^[a-z][\w-]*$/.test(node.localName)
    ? node.localName : `*[local-name()=${xpathLiteral(node.localName)} and namespace-uri()=${xpathLiteral(node.namespaceURI || '')}]`;
  const xpathClass = cls => `[contains(concat(' ', normalize-space(@class), ' '), ${xpathLiteral(` ${cls} `)})]`;
  const xpathStep = node => {
    const name = xpathTag(node);
    const siblings = Array.from(node.parentElement?.children || []).filter(sibling =>
      sibling.localName === node.localName && sibling.namespaceURI === node.namespaceURI);
    return siblings.length > 1 ? `${name}[${siblings.indexOf(node) + 1}]` : name;
  };
  const xpathSelector = (node, root = null) => {
    if (root === node) return '.';
    const path = [];
    for (let current = node; current && current !== root; current = current.parentElement) {
      if (!root && current.id && !/[0-9]{4,}/.test(current.id)) {
        const anchor = `//*[@id=${xpathLiteral(current.id)}]`;
        if (xpathNodes(anchor).length === 1) return [anchor, ...path].join('/');
      }
      path.unshift(xpathStep(current));
    }
    return (root ? './' : '/') + path.join('/');
  };

  const relativeXPath = (root, node, roots = [root], targets = [node]) => {
    if (root === node && roots.every((row, i) => row === targets[i])) return '.';
    const tag = xpathTag(node);
    const leaf = tag + stableClasses(node).map(xpathClass).join('');
    const candidates = [`.//${leaf}`, ...(node.matches('a[href]') ? [`.//${tag}[@href]`] : []),
      `.//${tag}`, xpathSelector(node, root)];
    return [...new Set(candidates)].find(selector =>
      roots.every((row, i) => {
        const matches = xpathNodes(selector, row);
        return matches.length === 1 && matches[0] === targets[i];
      })) || null;
  };

  const bounds = node => {
    const { x, y, width, height } = node.getBoundingClientRect();
    return { x, y, width, height };
  };
  const textOf = node => (node?.innerText || '').trim().replace(/\s+/g, ' ');
  const hasContent = node => {
    const content = 'a[href], img[src], [aria-label], input:not([type="hidden"]), select, textarea, video';
    return textOf(node) || node.matches(content) || node.querySelector(content);
  };
  const sampleOf = node => textOf(node) || node.getAttribute('aria-label') || node.getAttribute('alt')
    || node.querySelector('img[alt]')?.getAttribute('alt') || '';
  const findCollection = () => {
    let best = null;
    let depth = 0;
    for (let item = el; item?.parentElement && depth < 10; item = item.parentElement, depth++) {
      const parent = item.parentElement;
      if (parent === document.documentElement || (parent === document.body && !discover)) break;
      const tag = segmentFor(item);
      const classes = stableClasses(item).filter(c => !/^(odd|even|active|selected|current|is-active)$/.test(c));
      const classGroups = [classes, ...(classes.length > 1 ? classes.map(cls => [cls]) : []), ...(classes.length ? [[]] : [])];
      const siblings = [...parent.children];
      const hasLink = node => node.matches('a[href]') || !!node.querySelector('a[href]');
      const linked = hasLink(item);
      let hasClassGroup = false;
      for (const groupClasses of classGroups) {
        if (!groupClasses.length && hasClassGroup) continue;
        if (parent === document.body && !groupClasses.length) continue;
        const segment = [tag, ...groupClasses.map(CSS.escape)].join('.');
        const rows = siblings.filter(sibling => sibling.matches(segment));
        if (rows.length < 2 || rows.some(row => hasLink(row) !== linked
          || (!(discover && groupClasses.length) && !hasContent(row)))) continue;
        hasClassGroup ||= segment !== tag;
        const score = 2 * Math.log2(rows.length) + Number(linked) * 4
          + Number(item.matches('article, li, tr, [role="listitem"]')) * 5
          + Number(segment !== tag) * .25 - depth;
        if (!best || score > best.score) best = { item, parent, segment, groupClasses, rows, score };
      }
    }
    return best;
  };

  const matchesExactly = (found, expected) => found.length === expected.length && expected.every((node, i) => node === found[i]);
  const summarizeMatches = (selector, xpath, nodes, samples = nodes) => ({
    selector,
    xpathSelector: xpath && matchesExactly(xpathNodes(xpath), nodes) ? xpath : null,
    count: nodes.length,
    samples: samples.slice(0, 3).map(node => sampleOf(node).slice(0, 100)).filter(Boolean),
    boxes: nodes.map(bounds).filter(box => box.width > 0 && box.height > 0 && box.x < innerWidth
      && box.y < innerHeight && box.x + box.width > 0 && box.y + box.height > 0).slice(0, 32),
  });

  const getListSelectors = ({ item, parent, segment, groupClasses }) => [
    `${buildCss(parent)} > ${segment}`, `${xpathSelector(parent)}/${xpathTag(item)}${groupClasses.map(xpathClass).join('')}`,
  ];

  const readEach = (rows, field) => rows.map(row => {
    if (!field) return null;
    if (field === ':scope') return row;
    const matches = row.querySelectorAll(field);
    return matches.length === 1 ? matches[0] : null;
  });

  const describeCollection = (best) => {
    const { item, rows } = best;
    const [selector, xpath] = getListSelectors(best);
    const readAll = (field) => readEach(rows, field);
    const clickedLink = el.closest('a[href]');
    const links = item.querySelectorAll('a[href]');
    const link = clickedLink && item.contains(clickedLink) ? clickedLink : links.length === 1 ? links[0] : null;
    let fields = null;
    let titles = rows;
    if (link) {
      const linkSelector = [relativeSelector(item, link), 'a[href]'].find(field => {
        const candidates = readAll(field);
        return candidates[rows.indexOf(item)] === link
          && candidates.every(candidate => candidate?.matches('a[href]') && candidate.getAttribute('href')?.trim());
      });
      if (linkSelector) {
        const clickedText = link.contains(el) && textOf(el) && !/^\d+$/.test(textOf(el));
        const titleSelector = [clickedText ? relativeSelector(item, el) : linkSelector, linkSelector]
          .find(field => readAll(field).every(candidate => textOf(candidate)));
        if (titleSelector) {
          titles = readAll(titleSelector);
          fields = { titleSelector, linkSelector,
            titleXPath: relativeXPath(item, titles[rows.indexOf(item)], rows, titles),
            linkXPath: relativeXPath(item, link, rows, readAll(linkSelector)) };
        }
      }
    }
    return { ...summarizeMatches(selector, xpath, rows, titles), fields };
  };

  const discoverMatches = (best) => {
    if (!best) return [];
    const { item, rows } = best;
    const [listCss, listXPath] = getListSelectors(best);
    const list = summarizeMatches(listCss, listXPath, rows);
    if (item === el) return [{ kind: 'element', ...list }];

    const groups = [{ kind: 'list', ...list }];
    const classes = stableClasses(el);
    const relative = relativeSelector(item, el, (candidate) => readEach(rows, candidate).every(node =>
      node?.localName === el.localName && node.namespaceURI === el.namespaceURI
      && (!classes.length || classes.some(cls => node.classList.contains(cls)))));
    if (relative) {
      const nodes = readEach(rows, relative);
      const selector = relative.startsWith(':scope') ? listCss + relative.slice(6) : `${listCss} ${relative}`;
      const xpath = relativeXPath(item, el, rows, nodes);
      if (matchesExactly([...document.querySelectorAll(selector)], nodes)) {
        groups.unshift({ kind: 'element', ...summarizeMatches(selector, xpath ? listXPath + xpath.slice(1) : null, nodes) });
      }
    }
    return groups;
  };

  const cssSelector = buildCss(el);
  const collectionMatch = collection || discover ? findCollection() : null;
  const xpath = xpathSelector(el);
  const rect = el.getBoundingClientRect();
  const a = el.closest('a[href]');
  let root = null;
  if (relativeTo) {
    try {
      if (relativeStrategy === 'xpath') {
        const candidates = new Set(xpathNodes(relativeTo.replace(/^xpath=/, '')));
        for (let node = el; node; node = node.parentElement) {
          if (candidates.has(node)) { root = node; break; }
        }
      } else root = el.closest(relativeTo);
    } catch { /* Report no relative match for invalid selectors. */ }
  }
  const frame = ['iframe', 'frame'].includes(el.localName) && el.offsetWidth > 0 && el.offsetHeight > 0
    ? {
        scaleX: rect.width / el.offsetWidth,
        scaleY: rect.height / el.offsetHeight,
        left: el.clientLeft,
        top: el.clientTop,
      }
    : null;
  const describe = (node) => ({ tag: node.localName, id: node.id || '' });
  return {
    tag: el.tagName.toLowerCase(),
    cssSelector,
    xpathSelector: xpath,
    xpathMatchCount: xpathNodes(xpath).length,
    matchCount: document.querySelectorAll(cssSelector).length,
    text: (el.innerText || el.textContent || '').trim().slice(0, 120),
    href: a ? a.href : '',
    ...(collection ? { collection: collectionMatch ? describeCollection(collectionMatch) : null } : {}),
    ...(discover ? { discovery: discoverMatches(collectionMatch) } : {}),
    ...(relativeTo ? { relativeSelector: root ? relativeSelector(root, el) : null,
      relativeXPath: root ? relativeXPath(root, el) : null } : {}),
    ...(includeAttributes && a ? { linkSelector: buildCss(a),
      linkXPath: xpathSelector(a), linkRelativeSelector: root?.contains(a) ? relativeSelector(root, a) : null,
      linkRelativeXPath: root?.contains(a) ? relativeXPath(root, a) : null } : {}),
    role: el.getAttribute('role') || '',
    ...(includeAttributes ? {
      attributes: Array.from(el.attributes, attr => ({ name: attr.name, value: attr.value })),
      parent: el.parentElement ? describe(el.parentElement) : null,
      children: Array.from(el.children, describe),
    } : {}),
    boundingBox: bounds(el),
    frame
  };
}
"""


async def distill_live_dom(page: Page) -> dict[str, Any]:
    """Execute live DOM structural distillation inside the rendered Chromium page."""
    return await page.evaluate(_DOM_DISTILLER_JS)


async def pick_element_at_point(
    page: Page, x: float, y: float, *, include_attributes: bool = False,
    collection: bool = False, relative_to: str | None = None, relative_frame_chain: list[str] | None = None,
    relative_strategy: str = "css",
    discover: bool = False,
    navigation: list[int | str] | None = None,
) -> dict[str, Any] | None:
    """Inspect rendered DOM element at viewport coordinates (x, y) and synthesize a clean selector."""
    current = page.main_frame
    frame_chain: list[str] = []
    origin_x = origin_y = 0.0
    scale_x = scale_y = 1.0
    selected = None
    selection_context = None

    def screen_result(info: dict[str, Any], geometry: tuple[float, float, float, float], chain: list[str]) -> dict[str, Any]:
        ox, oy, sx, sy = geometry

        def screen_box(bounds: dict[str, float]) -> dict[str, float]:
            return {"x": ox + bounds["x"] * sx, "y": oy + bounds["y"] * sy,
                    "width": bounds["width"] * sx, "height": bounds["height"] * sy}

        result = {key: value for key, value in info.items() if key != "frame"}
        group = result.get("collection")
        if group:
            result["collection"] = {**group, "boxes": [screen_box(box) for box in group["boxes"]]}
        if "discovery" in result:
            result["discovery"] = [
                {**match, "boxes": [screen_box(box) for box in match["boxes"]]} for match in result["discovery"]
            ]
        return {**result, "frameChain": chain, "boundingBox": screen_box(info["boundingBox"])}

    for _ in range(8):
        args = {"x": x, "y": y, "includeAttributes": include_attributes and not navigation,
                "collection": collection and not navigation,
                "discover": discover and not navigation,
                "relativeTo": relative_to if frame_chain == (relative_frame_chain or []) else None,
                "relativeStrategy": relative_strategy}
        try:
            info = await current.evaluate(_POINT_PICKER_JS, args)
        except PlaywrightError:
            if selected is None:
                raise
            break
        if not info:
            break
        bounds = info["boundingBox"]
        frame_geometry = info["frame"]
        geometry = (origin_x, origin_y, scale_x, scale_y)
        selected = screen_result(info, geometry, list(frame_chain))
        selection_context = (current, args, geometry, list(frame_chain))
        if not frame_geometry or not frame_geometry["scaleX"] or not frame_geometry["scaleY"]:
            break

        local_scale_x = frame_geometry["scaleX"]
        local_scale_y = frame_geometry["scaleY"]
        local_x = bounds["x"] + frame_geometry["left"] * local_scale_x
        local_y = bounds["y"] + frame_geometry["top"] * local_scale_y
        x, y = (x - local_x) / local_scale_x, (y - local_y) / local_scale_y
        if x < 0 or y < 0:
            break
        try:
            handle = await current.query_selector(info["cssSelector"])
            if not handle:
                break
            try:
                child = await handle.content_frame()
            finally:
                await handle.dispose()
        except PlaywrightError:
            break
        if child is None:
            break

        frame_chain.append(info["cssSelector"])
        origin_x += local_x * scale_x
        origin_y += local_y * scale_y
        scale_x *= local_scale_x
        scale_y *= local_scale_y
        current = child
    if navigation and selection_context:
        frame, args, geometry, chain = selection_context
        info = await frame.evaluate(_POINT_PICKER_JS, {
            **args, "navigation": navigation, "includeAttributes": include_attributes,
            "collection": collection, "discover": discover,
        })
        return screen_result(info, geometry, chain) if info else None
    return selected


_DOM_SUBTREE_INSPECTOR_JS = r"""
({ selector, maxDepth, maxChildren, maxNodes, includeAttributes }) => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0;
  };

  let matches = [];
  try {
    matches = Array.from(document.querySelectorAll(selector || 'body'));
  } catch (err) {
    return {
      ok: false,
      url: window.location.href,
      selector: selector || 'body',
      matchedCount: 0,
      error: `Invalid selector: ${err && err.message ? err.message : String(err)}`
    };
  }

  if (!matches.length) {
    return {
      ok: false,
      url: window.location.href,
      selector: selector || 'body',
      matchedCount: 0,
      error: `Selector matched 0 elements on page (${window.location.href}).`
    };
  }

  const rootEl = matches.find(isVisible) || matches[0];
  let nodeCount = 0;
  let truncated = false;

  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  const KEEP_ATTRS = ['href', 'src', 'data-src', 'alt', 'title', 'name', 'type', 'placeholder', 'role', 'aria-label', 'datetime', 'value'];

  const readAttrs = (el) => {
    if (!includeAttributes || !el.attributes) return undefined;
    const out = {};
    for (const key of KEEP_ATTRS) {
      if (el.hasAttribute(key)) {
        const val = el.getAttribute(key);
        if (val !== null) out[key] = String(val).slice(0, 160);
      }
    }
    let dataCount = 0;
    for (const attr of Array.from(el.attributes)) {
      if (attr.name.startsWith('data-') && attr.name !== 'data-src' && !attr.name.startsWith('data-geefox-')) {
        out[attr.name] = String(attr.value || '').slice(0, 160);
        dataCount++;
        if (dataCount >= 6) break;
      }
    }
    return Object.keys(out).length ? out : undefined;
  };

  const directText = (el) => {
    const parts = [];
    for (const child of Array.from(el.childNodes || [])) {
      if (child.nodeType === 3) {
        const txt = (child.nodeValue || '').trim().replace(/\s+/g, ' ');
        if (txt) parts.push(txt);
      }
    }
    const own = parts.join(' ').trim();
    if (own) return own.slice(0, 120);
    if (!el.children || el.children.length === 0) {
      const leaf = (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ');
      return leaf ? leaf.slice(0, 120) : '';
    }
    return '';
  };

  const visit = (el, depth) => {
    if (!el || el.nodeType !== 1 || SKIP_TAGS.has(el.tagName)) return null;
    if (nodeCount >= maxNodes) {
      truncated = true;
      return null;
    }
    nodeCount++;

    const tag = el.tagName.toLowerCase();
    if (tag === 'svg') {
      return { tag: 'svg' };
    }

    const node = { tag };
    if (el.id) node.id = el.id;
    const classes = Array.from(el.classList || []).filter(c => c && c.length < 48).slice(0, 4);
    if (classes.length) node.classes = classes;
    const attrs = readAttrs(el);
    if (attrs) node.attrs = attrs;
    const text = directText(el);
    if (text) node.text = text;

    const shadowChildren = el.shadowRoot
      ? Array.from(el.shadowRoot.children || []).filter(c => !SKIP_TAGS.has(c.tagName))
      : [];
    const lightChildren = Array.from(el.children || []).filter(c => !SKIP_TAGS.has(c.tagName));
    if (el.shadowRoot) node.shadowRoot = true;

    const rawChildren = shadowChildren.length ? shadowChildren : lightChildren;
    node.childCount = rawChildren.length;

    if (rawChildren.length > 0) {
      if (depth >= maxDepth) {
        truncated = true;
        node.truncatedChildren = rawChildren.length;
      } else {
        const visited = [];
        const limit = Math.min(rawChildren.length, maxChildren);
        for (let i = 0; i < limit; i++) {
          if (nodeCount >= maxNodes) {
            truncated = true;
            break;
          }
          const childObj = visit(rawChildren[i], depth + 1);
          if (childObj) visited.push(childObj);
        }
        if (rawChildren.length > visited.length) {
          truncated = true;
          node.truncatedChildren = rawChildren.length - visited.length;
        }
        if (visited.length) node.children = visited;
      }
    }
    return node;
  };

  const tree = visit(rootEl, 0);
  return {
    ok: true,
    url: window.location.href,
    selector: selector || 'body',
    matchedCount: matches.length,
    truncated,
    nodeCount,
    tree,
  };
}
"""


async def inspect_dom_subtree(
    page: Page,
    selector: str = "body",
    *,
    max_depth: int = 4,
    max_children: int = 12,
    max_nodes: int = 120,
    include_attributes: bool = True,
    frame_chain: list[str] | None = None,
) -> dict[str, Any]:
    """Return a pruned, attribute-aware live DOM subtree for selector inspection."""
    chain = [str(f).strip() for f in (frame_chain or []) if str(f).strip()]
    target_frame: Frame = page.main_frame
    for frame_sel in chain:
        handle = None
        child: Frame | None = None
        try:
            handle = await target_frame.query_selector(frame_sel)
            if handle is None:
                return {
                    "ok": False,
                    "url": page.url,
                    "selector": selector or "body",
                    "matchedCount": 0,
                    "frameChain": chain,
                    "error": f"找不到匹配的 iframe: {frame_sel}",
                }
            child = await handle.content_frame()
        finally:
            if handle is not None:
                try:
                    await handle.dispose()
                except Exception:
                    pass
        if child is None:
            return {
                "ok": False,
                "url": page.url,
                "selector": selector or "body",
                "matchedCount": 0,
                "frameChain": chain,
                "error": f"元素 {frame_sel} 不是可访问的同源或可检视 frame。",
            }
        target_frame = child

    clamped_depth = min(8, max(1, int(max_depth)))
    clamped_children = min(30, max(1, int(max_children)))
    clamped_nodes = min(250, max(10, int(max_nodes)))

    result = await target_frame.evaluate(
        _DOM_SUBTREE_INSPECTOR_JS,
        {
            "selector": (selector or "body").strip() or "body",
            "maxDepth": clamped_depth,
            "maxChildren": clamped_children,
            "maxNodes": clamped_nodes,
            "includeAttributes": bool(include_attributes),
        },
    )
    if isinstance(result, dict):
        result["frameChain"] = chain
    return result


_PAGE_DIAGNOSTICS_JS = r"""
() => {
  const body = document.body;
  const text = (body ? body.innerText : '') || '';
  const trimmed = text.trim();
  const hasPasswordInput = Boolean(document.querySelector('input[type="password"]'));
  const iframeCount = document.querySelectorAll('iframe').length;
  const hasChallengeDom = Boolean(
    document.querySelector('#challenge-running, #cf-challenge-running, .cf-turnstile, iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"]')
  );
  return {
    finalUrl: window.location.href,
    title: document.title || '',
    textLength: trimmed.length,
    hasPasswordInput,
    iframeCount,
    hasChallengeDom,
    bodySample: trimmed.slice(0, 600),
  };
}
"""

_LOGIN_URL_RE = re.compile(r"/(?:login|signin|sign-in|passport|auth|account/login)(?:/|$|\?)", re.IGNORECASE)
_LOGIN_TEXT_RE = re.compile(r"(请先登录|扫码登录|账号登录|密码登录|sign\s*in|log\s*in)", re.IGNORECASE)
_BOT_CHALLENGE_RE = re.compile(
    r"(just a moment|checking your browser|cf-turnstile|recaptcha|hcaptcha|geetest|"
    r"verify you are human|人机验证|滑块验证|安全验证|拖动滑块|完成验证)",
    re.IGNORECASE,
)


def _normalize_compare_url(raw_url: str) -> tuple[str, str]:
    candidate = raw_url.strip()
    if candidate and not candidate.startswith(("http://", "https://", "file://")):
        candidate = f"https://{candidate}"
    parts = urlsplit(candidate)
    path = parts.path.rstrip("/") or "/"
    return parts.netloc.lower(), path


async def detect_page_diagnostics(
    page: Page,
    *,
    main_status: int | None = None,
    initial_url: str | None = None,
    console_errors: list[str] | None = None,
) -> dict[str, Any]:
    """Detect login walls, bot challenges, HTTP errors, redirects, and skeleton pages."""
    snap = await page.evaluate(_PAGE_DIAGNOSTICS_JS)
    final_url = str(snap.get("finalUrl") or page.url or "")
    title = str(snap.get("title") or "")
    text_length = int(snap.get("textLength") or 0)
    has_password = bool(snap.get("hasPasswordInput"))
    has_challenge_dom = bool(snap.get("hasChallengeDom"))
    body_sample = str(snap.get("bodySample") or "")

    redirected_from: str | None = None
    if initial_url:
        try:
            if _normalize_compare_url(initial_url) != _normalize_compare_url(final_url):
                redirected_from = initial_url
        except ValueError:
            pass

    combined_text = f"{title}\n{body_sample}"
    suspected_login_wall = bool(
        _LOGIN_URL_RE.search(final_url)
        or (has_password and text_length < 2500)
        or (_LOGIN_TEXT_RE.search(combined_text) and text_length < 800)
    )
    suspected_bot_challenge = bool(
        (main_status in (403, 429, 503))
        or has_challenge_dom
        or _BOT_CHALLENGE_RE.search(combined_text)
    )
    empty_or_skeleton = bool(final_url != "about:blank" and text_length < 80)

    warnings: list[str] = []
    if main_status is not None and main_status >= 400:
        warnings.append(f"主文档返回 HTTP {main_status}")
    if redirected_from:
        warnings.append(f"页面发生跳转：{redirected_from} → {final_url}")
    if suspected_bot_challenge:
        warnings.append("检测到疑似人机验证/反爬挑战页面（如 403/429/验证码/Cloudflare）")
    if suspected_login_wall:
        warnings.append("页面疑似为登录页或触发了登录墙（可能需要登录态或 control.human_checkpoint）")
    if empty_or_skeleton and not suspected_bot_challenge:
        warnings.append("页面可见正文极少（<80字符），可能处于骨架屏加载、CSR 未完成或内容被拦截")

    recent_console = list(console_errors or [])
    return {
        "httpStatus": main_status,
        "finalUrl": final_url,
        "redirectedFrom": redirected_from,
        "textLength": text_length,
        "hasPasswordInput": has_password,
        "suspectedLoginWall": suspected_login_wall,
        "suspectedBotChallenge": suspected_bot_challenge,
        "emptyOrSkeleton": empty_or_skeleton,
        "consoleErrorCount": len(recent_console),
        "consoleErrors": recent_console[-3:],
        "warnings": warnings,
    }
