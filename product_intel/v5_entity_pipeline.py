"""Production v5 Entity-First Open-Attribute Luxury Product Pipeline.

Zero image vectors anywhere! Pure multimodal VLM + Keenable direct tool-calling:
  Step 1: Pure-text skeleton extraction (WeMM-Ecom-35B) -> category, brand, model_code, source clues, SKU fields
  Step 2: Multimodal photo+clues -> Keenable search to recover missing model codes (no pre-clustering!)
  Step 3: Pure-VLM visual grouping inside each (brand, model_code) bucket -> Standard Products + aggregated source-DB multi-value attributes
  Step 4: Multimodal photo+source-DB -> Keenable open-schema enrichment with sequential session reuse per model/brand
  Step 5: Clean independent Vision Referee -> multi-value visual recommendation + contradiction additions + missing visual supplements
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, defaultdict
import hashlib
import io
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlencode

import httpx
from PIL import Image

from product_intel.store import ProductIntelStore
from product_intel.v3_hybrid_pipeline import (
    ANY_IMG_RE,
    MD_IMG_RE,
    NOISY_MODEL_PATTERNS,
    get_domain,
    is_banned_aggregator,
    is_junk_image_url,
    is_valid_model_code,
    normalize_brand_for_cache,
    validate_and_cache_ref_images,
)
from product_intel.v4_single_pass_vlm import (
    PLACEHOLDER_NOISE,
    _parse_json_lenient,
    fetch_image_for_single_pass,
)
from product_intel.v5_store import (
    PENDING_MODEL_CODE,
    PENDING_NORM_MODEL,
    norm_attr_name_key,
    norm_attr_value_key,
    norm_model_key,
)

KEENABLE_BASE_URL = "https://api.keenable.ai"
KEENABLE_USER_AGENT = "@keenable/dsh-keenable/0.1.2 (+https://github.com/keenableai/dsh-keenable)"

DATASET_DISPLAY_LABELS: dict[str, str] = {
    "xbiao_watch_products": "腕表之家",
    "std_sku_products": "标准商品库",
    "lxa_market_products": "奢品市场库",
    "ahs_unmapped_sku_products": "爱回收待映射库",
    "dw_saas_dwd_ahs_sku_spu_info": "SaaS SPU库",
}

SKU_ONLY_ATTR_NAMES = {
    "尺码", "码数", "鞋码", "圈号", "手寸", "成色", "新旧程度", "价格", "售价", "公价",
    "市场价", "回收价", "库存", "商品编号", "sku", "id", "发货地", "来源",
}

BANNED_NON_ATTR_KEYWORDS = (
    "价格", "售价", "原价", "现价", "回收价", "成色", "新旧", "库存", "发货", "运费",
    "退换", "保修", "发票", "赠品", "鉴定", "店铺", "卖家", "链接", "url", "sku", "spu",
)

OG_IMAGE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\'](https?://[^"\']+)["\']',
    re.I,
)
OG_IMAGE_REV_RE = re.compile(
    r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
    re.I,
)
JSONLD_IMG_RE = re.compile(r'"image"\s*:\s*(?:\[\s*)?"(https?://[^"\\]+\.(?:jpg|jpeg|png|webp)[^"\\]*)"', re.I)

KEENABLE_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web via Keenable for official brand pages, authorized dealers, and luxury product databases.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Concise search query (e.g. brand + model code or brand + visual features)"},
                    "max_results": {"type": "integer", "description": "Number of results (default 8, max 12)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch the full markdown content of a product page URL returned by web_search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Exact http(s) URL from web_search results"},
                },
                "required": ["url"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Direct Async Keenable REST Client
# ---------------------------------------------------------------------------


class KeenableClient:
    """Direct async Keenable /v1/search + /v1/fetch client (same official API as @keenable/dsh-keenable)."""

    def __init__(self, api_key: str, *, base_url: str = KEENABLE_BASE_URL, max_concurrency: int = 16) -> None:
        self.api_key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")
        self._sem = asyncio.Semaphore(max_concurrency)

    def _headers(self, has_body: bool = False) -> dict[str, str]:
        h = {
            "accept": "application/json",
            "user-agent": KEENABLE_USER_AGENT,
            "x-keenable-title": "dsh-keenable",
        }
        if has_body:
            h["content-type"] = "application/json"
        if self.api_key:
            h["x-api-key"] = self.api_key
        return h

    async def search(self, client: httpx.AsyncClient, query: str, max_results: int = 8) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"results": [], "error": "empty_query"}
        url = f"{self.base_url}/v1/search" + ("" if self.api_key else "/public")
        body = {
            "query": q,
            "snippet_max_length": 1200,
            "max_results": max(1, min(12, int(max_results or 8))),
        }
        async with self._sem:
            for attempt in range(2):
                try:
                    resp = await client.post(url, headers=self._headers(True), json=body, timeout=30.0)
                    if resp.status_code == 429 and attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    raw = data.get("results") or []
                    cleaned = []
                    for it in raw:
                        if not isinstance(it, dict):
                            continue
                        u = str(it.get("url") or "").strip()
                        if not u.startswith(("http://", "https://")) or is_banned_aggregator(u):
                            continue
                        cleaned.append({
                            "title": str(it.get("title") or "").strip()[:180],
                            "url": u,
                            "snippet": str(it.get("snippet") or it.get("description") or "").strip()[:1100],
                        })
                    return {"results": cleaned}
                except Exception as exc:
                    if attempt == 0:
                        await asyncio.sleep(0.8)
                        continue
                    return {"results": [], "error": str(exc)[:200]}
        return {"results": []}

    async def fetch(self, client: httpx.AsyncClient, target_url: str, max_chars: int = 18000) -> dict[str, Any]:
        u = (target_url or "").strip()
        if not u.startswith(("http://", "https://")) or is_banned_aggregator(u):
            return {"url": u, "error": "blocked_or_invalid_url", "content": ""}
        qs = urlencode({"url": u, "max_chars": str(max_chars), "live": "true"})
        ep = f"{self.base_url}/v1/fetch" + ("" if self.api_key else "/public") + f"?{qs}"
        async with self._sem:
            for attempt in range(2):
                try:
                    resp = await client.get(ep, headers=self._headers(False), timeout=35.0)
                    if resp.status_code == 429 and attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    title = str(data.get("title") or "").strip()
                    content = str(data.get("content") or "")
                    if len(content) > max_chars:
                        content = content[:max_chars] + "\n...[truncated]"
                    return {"url": str(data.get("url") or u), "title": title, "content": content}
                except Exception as exc:
                    if attempt == 0:
                        await asyncio.sleep(0.8)
                        continue
                    return {"url": u, "error": str(exc)[:200], "content": ""}
        return {"url": u, "content": ""}


async def _fetch_og_image_fallback(client: httpx.AsyncClient, page_urls: list[str]) -> list[dict[str, str]]:
    """Lightweight HTML meta og:image / JSON-LD image fallback for A/B product pages whose markdown omitted image URLs."""
    cands: list[dict[str, str]] = []
    seen: set[str] = set()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    }
    for pu in page_urls[:3]:
        if not pu.startswith("http") or is_banned_aggregator(pu):
            continue
        try:
            resp = await client.get(pu, headers=headers, follow_redirects=True, timeout=10.0)
            if resp.status_code != 200:
                continue
            html = resp.text[:120000]
            found: list[str] = []
            for rx in (OG_IMAGE_RE, OG_IMAGE_REV_RE, JSONLD_IMG_RE):
                for m in rx.finditer(html):
                    iu = m.group(1).strip()
                    if iu not in found:
                        found.append(iu)
            for iu in found[:3]:
                if iu in seen or is_junk_image_url(iu) or is_banned_aggregator(iu):
                    continue
                seen.add(iu)
                cands.append({"url": iu, "page_url": pu, "alt": "og_image", "pickedBy": "og_fallback"})
                if len(cands) >= 3:
                    return cands
        except Exception:
            continue
    return cands


# ---------------------------------------------------------------------------
# Helpers: Image Download & Byte-Exact Dedup (NO semantic vectors!)
# ---------------------------------------------------------------------------


async def _load_image_1024_with_hash(client: httpx.AsyncClient, img_url: str) -> tuple[str | None, str, dict[str, Any]]:
    """Download product image, normalize to <=1024px JPEG data_url, and return exact SHA256 hash of JPEG bytes."""
    if not img_url or not str(img_url).startswith(("http://", "https://")):
        return None, "", {"status": "no_url"}
    data_url, audit = await fetch_image_for_single_pass(client, img_url, max_edge=1024)
    if not data_url:
        return None, "", audit
    b64_part = data_url.split(",", 1)[-1]
    digest = hashlib.sha256(b64_part.encode("ascii")).hexdigest()[:20]
    return data_url, digest, audit


def _dataset_label(dataset_name: str) -> str:
    return DATASET_DISPLAY_LABELS.get(dataset_name, dataset_name or "源商品库")


def _is_valid_open_attr_name(name: str) -> bool:
    s = (name or "").strip()
    if not s or len(s) > 24:
        return False
    low = s.lower()
    if s in SKU_ONLY_ATTR_NAMES or low in SKU_ONLY_ATTR_NAMES:
        return False
    if any(b in low for b in BANNED_NON_ATTR_KEYWORDS):
        return False
    return True


def _is_valid_open_attr_value(val: str) -> bool:
    s = (val or "").strip()
    if not s or len(s) > 120:
        return False
    low = s.lower()
    if low in PLACEHOLDER_NOISE:
        return False
    if any(s.startswith(p) for p in ("未公开", "未确认", "暂不确认", "暂无", "未知", "无数据", "不详")):
        return False
    return True


def _extract_tool_urls_from_text(text: str, exact_urls: set[str], md_imgs: list[tuple[str, str]]) -> None:
    for m in MD_IMG_RE.finditer(text):
        u = m.group(2).strip().rstrip(".,;:")
        exact_urls.add(u)
        md_imgs.append((m.group(1).strip(), u))
    for m in ANY_IMG_RE.finditer(text):
        exact_urls.add(m.group(0).strip().rstrip(".,;:"))


# ---------------------------------------------------------------------------
# Step 1: Pure-Text Skeleton Extraction (WeMM-Ecom-35B)
# ---------------------------------------------------------------------------


def build_v5_stage1_prompt() -> str:
    return """你是顶级奢侈品数据清洗专家。当前为【第一步：纯文本骨架与源属性提取】，不看图。

请严格从给定的商品标题与源表字段中提取：
1. category：主品类，从「腕表、鞋靴、箱包、首饰/饰品、服装、非主品类」选一个。独立表带、独立链绳、空盒、赠品归「非主品类」。
2. brand：规范品牌名（尽量给常见中英或规范名，如 ROLEX/劳力士、LOUIS VUITTON/路易威登）。
3. model_code：商品原始型号/货号。**铁律**：完整保留空格分隔的多段奢品货号（如 408210 C2000 1000、G45560 B15742 NV504、H211954Z H90）；如果是「编码款」「无货号」「经典款」等占位词则留空 ""。
4. clues：从源文本中明确读出的所有商品客观属性（开放式中文简洁属性名 → 单值），例如 系列、款式、主颜色、表盘颜色、表壳材质、表径、机芯类型、外部材质、五金颜色、图案、领型、袖长、产地 等；严禁编造文本里没写的东西！不要把价格、成色、库存、尺码塞进 clues。
5. sku_fields：单件级字段（仅在文本明确出现时填），例如 尺码、圈号、成色、公价。

严格返回合法纯 JSON（无 markdown 围栏；字符串值内不要出现未转义英文双引号）：
{
  "category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "brand": "品牌",
  "model_code": "原始型号或空字符串",
  "clues": {
    "系列": "...",
    "主颜色": "..."
  },
  "sku_fields": {
    "尺码": "..."
  }
}"""


async def run_v5_stage1_skeleton(
    samples: list[dict[str, Any]],
    *,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "tencent/WeMM-Ecom-35B-A3B-FP8",
    concurrency: int = 16,
) -> list[dict[str, Any]]:
    sys_prompt = build_v5_stage1_prompt()
    sem = asyncio.Semaphore(concurrency)

    async def _one(client: httpx.AsyncClient, it: dict[str, Any]) -> dict[str, Any]:
        bound = it.get("boundFields") or {}
        raw_title = str(it.get("rawTitle") or it.get("title") or "")
        lines = [f"标题：{raw_title}"]
        if it.get("dataset"):
            lines.append(f"来源数据集：{it['dataset']}")
        for k, v in bound.items():
            sv = str(v or "").strip()
            if sv and k not in ("image", "images", "img", "pic"):
                lines.append(f"{k}: {sv[:320]}")
        user_text = "\n".join(lines)

        t0 = time.perf_counter()
        async with sem:
            try:
                body = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_text},
                    ],
                    "temperature": 0.0,
                    "max_tokens": 1100,
                    "response_format": {"type": "json_object"},
                    "chat_template_kwargs": {"enable_thinking": False},
                }
                resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=90.0)
                resp.raise_for_status()
                parsed = _parse_json_lenient(resp.json()["choices"][0]["message"]["content"])

                cat_alias = {
                    "腕表": "腕表", "手表": "腕表", "鞋靴": "鞋靴", "鞋履": "鞋靴",
                    "箱包": "箱包", "首饰": "首饰/饰品", "珠宝": "首饰/饰品", "首饰/饰品": "首饰/饰品",
                    "服装": "服装", "服饰": "服装", "非主品类": "非主品类",
                }
                raw_cat = str(parsed.get("category") or it.get("expectedCategory") or "非主品类").strip()
                cat = cat_alias.get(raw_cat, str(it.get("expectedCategory") or "非主品类"))

                brand = str(parsed.get("brand") or "").strip()
                if not brand:
                    for bk in ("brand_name", "brand", "brand_name_en", "brand_name_cn"):
                        bv = str(bound.get(bk) or "").strip()
                        if bv and bv.lower() not in PLACEHOLDER_NOISE:
                            brand = bv
                            break

                mc = str(parsed.get("model_code") or "").strip()
                # Recover clean ASCII model_code from structured bound fields when present & longer
                for mk in ("model", "model_no", "model_code", "sku_code", "sku_name", "style_code", "item_no", "product_code", "货号", "型号"):
                    bv = str(bound.get(mk) or "").strip()
                    if bv and re.fullmatch(r"[A-Za-z0-9._/\- ]+", bv) and is_valid_model_code(bv):
                        if not mc or (len(bv) > len(mc) and bv.upper().startswith(mc.upper())):
                            mc = bv
                            break

                valid_mc = is_valid_model_code(mc)
                if not valid_mc:
                    mc = ""

                raw_clues = parsed.get("clues") if isinstance(parsed.get("clues"), dict) else {}
                clues: dict[str, str] = {}
                for k, v in raw_clues.items():
                    kn = str(k).strip()
                    vn = "、".join(str(x).strip() for x in v if str(x).strip()) if isinstance(v, list) else str(v or "").strip()
                    if _is_valid_open_attr_name(kn) and _is_valid_open_attr_value(vn):
                        if kn not in ("品牌", "型号", "货号", "品类"):
                            clues[kn] = vn

                raw_sku = parsed.get("sku_fields") if isinstance(parsed.get("sku_fields"), dict) else {}
                sku_fields = {
                    str(k).strip(): str(v).strip()
                    for k, v in raw_sku.items()
                    if str(k).strip() and str(v or "").strip() and str(v).strip().lower() not in PLACEHOLDER_NOISE
                }

                return {
                    **it,
                    "status": "ok",
                    "category": cat,
                    "brand": brand,
                    "normBrand": normalize_brand_for_cache(brand),
                    "rawModelCode": mc,
                    "hasValidModelCode": valid_mc,
                    "clues": clues,
                    "skuFields": sku_fields,
                    "latencySec": round(time.perf_counter() - t0, 2),
                }
            except Exception as exc:
                return {
                    **it,
                    "status": "error",
                    "error": str(exc)[:200],
                    "category": str(it.get("expectedCategory") or "非主品类"),
                    "brand": str(bound.get("brand_name") or bound.get("brand") or ""),
                    "normBrand": normalize_brand_for_cache(str(bound.get("brand_name") or bound.get("brand") or "")),
                    "rawModelCode": "",
                    "hasValidModelCode": False,
                    "clues": {},
                    "skuFields": {},
                    "latencySec": round(time.perf_counter() - t0, 2),
                }

    async with httpx.AsyncClient(trust_env=False) as client:
        return list(await asyncio.gather(*[_one(client, it) for it in samples]))


# ---------------------------------------------------------------------------
# Generic Qwen4 Multimodal Tool-Calling Loop (with Session Continuation!)
# ---------------------------------------------------------------------------


async def _run_qwen_tool_turn(
    client: httpx.AsyncClient,
    keenable: KeenableClient,
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    model_name: str,
    max_rounds: int = 6,
    max_tokens: int = 2400,
    temperature: float = 0.0,
) -> tuple[str, int, set[str], list[tuple[str, str]], list[str]]:
    """Execute one multimodal user turn in `messages` (mutating `messages` in-place for multi-turn session reuse!).

    Returns (final_assistant_text, tool_result_count, exact_tool_urls, md_imgs, fetched_page_urls).
    """
    tool_result_count = 0
    exact_urls: set[str] = set()
    md_imgs: list[tuple[str, str]] = []
    fetched_pages: list[str] = []

    for rnd in range(max_rounds + 1):
        allow_tools = rnd < max_rounds
        body: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if allow_tools:
            body["tools"] = KEENABLE_TOOLS_SCHEMA
            body["tool_choice"] = "auto"

        resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=180.0)
        resp.raise_for_status()
        msg = resp.json()["choices"][0]["message"]
        tcalls = msg.get("tool_calls") or []
        content = str(msg.get("content") or "")

        if tcalls and allow_tools:
            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": tcalls,
            })
            # Execute tool calls concurrently within this round
            async def _exec_tc(tc: dict[str, Any]) -> tuple[str, str, str]:
                tc_id = str(tc.get("id") or f"call_{rnd}")
                fn = tc.get("function") or {}
                fname = str(fn.get("name") or "")
                try:
                    fargs = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    fargs = {}
                if fname == "web_search":
                    res = await keenable.search(client, str(fargs.get("query") or ""), int(fargs.get("max_results") or 8))
                    return tc_id, fname, json.dumps(res, ensure_ascii=False)
                if fname == "web_fetch":
                    u = str(fargs.get("url") or "")
                    res = await keenable.fetch(client, u)
                    if res.get("content"):
                        fetched_pages.append(str(res.get("url") or u))
                    return tc_id, fname, json.dumps(res, ensure_ascii=False)
                return tc_id, fname, json.dumps({"error": f"unknown tool {fname}"})

            results = await asyncio.gather(*[_exec_tc(tc) for tc in tcalls])
            for tc_id, fname, payload_str in results:
                tool_result_count += 1
                _extract_tool_urls_from_text(payload_str, exact_urls, md_imgs)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": fname,
                    "content": payload_str[:22000],
                })
            continue

        messages.append({"role": "assistant", "content": content})
        return content, tool_result_count, exact_urls, md_imgs, fetched_pages

    return "", tool_result_count, exact_urls, md_imgs, fetched_pages


# ---------------------------------------------------------------------------
# Step 2: Multimodal Photo + Clues Search to Recover Missing Model Codes
# ---------------------------------------------------------------------------


def build_v5_stage2_model_recovery_prompt() -> str:
    return """你是顶级奢侈品型号鉴定专家。当前商品**缺失官方型号**，请直接结合【商品实拍图】和【源属性线索】，调用 web_search / web_fetch 查证该商品对应的准确官方型号（Model Code / Reference / Style Code）。

严格纪律：
1. 先仔细看图（轮廓、材质纹路、颜色、五金色、表盘/表圈、Logo、扣具、装饰细节），结合品牌和源线索组合精准英文/中文关键词调用 web_search；
2. 找到高度疑似商品页后，调用 web_fetch 核对页面描述与图片特征是否与实拍图完全一致；
3. **严禁瞎猜或编造型号！** 只有当权威网页（品牌官网、授权经销商、知名奢品数据库）明确给出的款式、颜色、材质、尺寸特征与实拍图高度吻合且能锁定唯一型号时，才填写 resolved_model_code 且设 confidence="high"；
4. 若同一外观跨多代或多色号无法从图和线索唯一锁定（例如普通老花无码款可能有多个历史号），resolved_model_code 必须留空 ""，把可能的相关款号放进 candidate_models，设 confidence="ambiguous" 或 "not_found"。

严格返回合法纯 JSON（无 markdown 围栏；字符串值内严禁出现未转义英文双引号）：
{
  "resolved_model_code": "唯一确认的官方型号或空字符串",
  "confidence": "high|ambiguous|not_found",
  "candidate_models": ["候选型号1", "候选型号2"],
  "confirmed_category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "confirmed_brand": "规范品牌名",
  "note": "简短人话说明看图与网页核对过程及依据",
  "sources": [{"title": "来源标题", "url": "https://..."}]
}"""


async def run_v5_stage2_recover_models(
    s1_items: list[dict[str, Any]],
    *,
    keenable: KeenableClient,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "Qwen/Qwen4-35B-A3B-FP8",
    concurrency: int = 8,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Run multimodal photo+clues Keenable search ONLY on records missing a valid model code (zero vector pre-clustering!)."""
    sys_prompt = build_v5_stage2_model_recovery_prompt()
    sem = asyncio.Semaphore(concurrency)

    async def _one(client: httpx.AsyncClient, it: dict[str, Any]) -> dict[str, Any]:
        if it.get("hasValidModelCode"):
            return {
                **it,
                "resolvedModelCode": it.get("rawModelCode") or "",
                "normModel": norm_model_key(it.get("rawModelCode") or ""),
                "modelResolutionSource": "source_text",
                "modelRecoveryNote": "",
                "candidateModels": [],
            }

        t0 = time.perf_counter()
        img_url = str(it.get("imageUrl") or "")
        data_url, img_hash, _ = await _load_image_1024_with_hash(client, img_url)
        if not data_url:
            out = {
                **it,
                "imageHash": "",
                "resolvedModelCode": PENDING_MODEL_CODE,
                "normModel": PENDING_NORM_MODEL,
                "modelResolutionSource": "pending_model",
                "modelRecoveryNote": "无实拍图，无法看图反查唯一型号，归入待定型号",
                "candidateModels": [],
            }
            if progress_cb:
                progress_cb(out)
            return out

        clues_text = json.dumps(it.get("clues") or {}, ensure_ascii=False)
        user_parts: list[dict[str, Any]] = [
            {"type": "text", "text": "【待反查型号的商品实拍图】"},
            {"type": "image_url", "image_url": {"url": data_url}},
            {
                "type": "text",
                "text": (
                    f"原始标题：{it.get('rawTitle', '')}\n"
                    f"初判分类：{it.get('category', '')}\n"
                    f"品牌：{it.get('brand', '')}\n"
                    f"源属性线索：{clues_text}\n"
                    "请结合实拍图与源属性线索联网搜索并验证，能唯一确认官方型号则填 resolved_model_code，不能唯一确认则留空。"
                ),
            },
        ]

        async with sem:
            try:
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_parts},
                ]
                raw_text, tc_cnt, _, _, _ = await _run_qwen_tool_turn(
                    client, keenable, messages, base_url=base_url, model_name=model_name, max_rounds=5, max_tokens=1400
                )
                parsed = _parse_json_lenient(raw_text)
                rmc = str(parsed.get("resolved_model_code") or "").strip()
                conf = str(parsed.get("confidence") or "not_found").strip().lower()
                cands = [str(x).strip() for x in (parsed.get("candidate_models") or []) if str(x).strip()][:5]
                note = str(parsed.get("note") or "").strip()
                if tc_cnt >= 1 and conf == "high" and is_valid_model_code(rmc):
                    res_src = "vision_search_recovered"
                    eff_mc = rmc
                    eff_nm = norm_model_key(rmc)
                else:
                    res_src = "pending_model"
                    eff_mc = PENDING_MODEL_CODE
                    eff_nm = PENDING_NORM_MODEL
                    if rmc and rmc not in cands:
                        cands.insert(0, rmc)
                new_cat = str(parsed.get("confirmed_category") or it.get("category") or "").strip()
                new_brand = str(parsed.get("confirmed_brand") or it.get("brand") or "").strip()
                out = {
                    **it,
                    "category": new_cat or it.get("category"),
                    "brand": new_brand or it.get("brand"),
                    "normBrand": normalize_brand_for_cache(new_brand or it.get("brand") or ""),
                    "imageHash": img_hash,
                    "resolvedModelCode": eff_mc,
                    "normModel": eff_nm,
                    "modelResolutionSource": res_src,
                    "modelRecoveryNote": note,
                    "candidateModels": cands,
                    "recoveryToolCalls": tc_cnt,
                    "recoveryLatencySec": round(time.perf_counter() - t0, 2),
                }
            except Exception as exc:
                out = {
                    **it,
                    "imageHash": img_hash,
                    "resolvedModelCode": PENDING_MODEL_CODE,
                    "normModel": PENDING_NORM_MODEL,
                    "modelResolutionSource": "pending_model",
                    "modelRecoveryNote": f"带图反查异常：{str(exc)[:120]}",
                    "candidateModels": [],
                }
            if progress_cb:
                progress_cb(out)
            return out

    async with httpx.AsyncClient(trust_env=False) as client:
        return list(await asyncio.gather(*[_one(client, it) for it in s1_items]))


# ---------------------------------------------------------------------------
# Step 3: Pure-VLM Visual Grouping Inside Each Model Bucket (ZERO Vectors!)
# ---------------------------------------------------------------------------


def build_v5_stage3_partition_prompt() -> str:
    return """你是极其严谨的奢侈品视觉比对专家。下面给你展示归属同一型号桶的多张商品实拍图（图1、图2……）。

你的唯一任务：**纯粹只看图片外观**，判断哪些图拍的是**同一个商品**，哪些图是**不同的商品**！

绝对原则（只看图，不搞例外）：
1. 只要肉眼可见外观一致（同一款式、同一配色、同一表盘/表圈/表带颜色与材质、同一五金色、同一花纹材质），哪怕拍摄角度、背景、光线、构图、清晰度、轻微使用痕迹不同 → **归为同一组**！
2. 只要肉眼可见存在明确外观差异（例如不同颜色、不同表盘色/时标、不同表带颜色或钢带vs皮带、金扣vs银扣、不同材质纹理、不同版型尺寸感、或者混进来的错图/完全不同品类）→ **必须拆分成不同组**！
3. 为每一组写一个极简中文外观特征短标签 variant_label（6–16字，用来区分同型号下的不同组，如「蓝盘条钉 · 钢带」「棕皮带 · 罗马字」「疑似错图 · 黄色水桶包」），并挑该组里最清晰完整的一张图序号作 rep_index。

严格返回合法纯 JSON（无 markdown 围栏；每个输入图序号 1..N 必须且只能出现一次）：
{
  "groups": [
    {
      "indices": [1, 3],
      "rep_index": 1,
      "variant_label": "外观特征短标签",
      "reason": "简短人话说明为何同组或独立成组"
    }
  ]
}"""


def build_v5_stage3_incremental_prompt() -> str:
    return """你是极其严谨的奢侈品视觉比对专家。
前半部分是【已有标准商品组的代表图】（G1、G2……），后半部分是【新来的待归组实拍图】（N1、N2……）。

**纯粹只看图片外观（不搞例外）**：
- 若某张新图 Ni 与某个已有组代表图 Gk 外观完全一致（同款同色同材质同五金同表带，仅角度/光线/背景不同）→ 归入 Gk（assign_to: "Gk"）。
- 若某张新图 Ni 与所有已有组都有肉眼可见的外观差异（不同颜色/盘面/表带/五金/材质，或错图）→ 新开一组（assign_to: "NEW_1" 等；若本批多张新图彼此是同一新外观，可用同一个 "NEW_1"）。

严格返回合法纯 JSON（无 markdown 围栏）：
{
  "assignments": [
    {
      "new_index": 1,
      "assign_to": "G1 或 NEW_1",
      "variant_label": "若新开组则给简短中文外观标签，归入已有组留空",
      "reason": "简短人话理由"
    }
  ]
}"""


async def _vlm_partition_small_bucket(
    client: httpx.AsyncClient,
    unique_imgs: list[dict[str, Any]],
    *,
    base_url: str,
    model_name: str,
    brand: str,
    model_code: str,
) -> list[dict[str, Any]]:
    """1-shot pure-VLM partition for a bucket with 2..8 unique photos."""
    parts: list[dict[str, Any]] = [
        {"type": "text", "text": f"型号桶：{brand} {model_code}，共 {len(unique_imgs)} 张不同实拍图。请纯看图分组："}
    ]
    for i, u in enumerate(unique_imgs, start=1):
        parts.append({"type": "text", "text": f"【图{i}】"})
        parts.append({"type": "image_url", "image_url": {"url": u["dataUrl"]}})

    body = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": build_v5_stage3_partition_prompt()},
            {"role": "user", "content": parts},
        ],
        "temperature": 0.0,
        "max_tokens": 1200,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=150.0)
    resp.raise_for_status()
    parsed = _parse_json_lenient(resp.json()["choices"][0]["message"]["content"])

    n = len(unique_imgs)
    used: set[int] = set()
    out_groups: list[dict[str, Any]] = []
    for g in (parsed.get("groups") or []):
        idxs = [int(x) for x in (g.get("indices") or []) if isinstance(x, int) and 1 <= x <= n and x not in used]
        if not idxs:
            continue
        used.update(idxs)
        rep = int(g.get("rep_index") or idxs[0])
        if rep not in idxs:
            rep = idxs[0]
        out_groups.append({
            "unique_indices": [i - 1 for i in idxs],
            "rep_unique_index": rep - 1,
            "variant_label": str(g.get("variant_label") or "").strip()[:40],
            "reason": str(g.get("reason") or "纯看图一致归组").strip()[:160],
        })
    # Safety: any unmentioned photo gets its own singleton group
    for i in range(1, n + 1):
        if i not in used:
            out_groups.append({
                "unique_indices": [i - 1],
                "rep_unique_index": i - 1,
                "variant_label": "独立外观款",
                "reason": "兜底独立成组",
            })
    return out_groups


async def _vlm_partition_large_bucket(
    client: httpx.AsyncClient,
    unique_imgs: list[dict[str, Any]],
    *,
    base_url: str,
    model_name: str,
    brand: str,
    model_code: str,
) -> list[dict[str, Any]]:
    """Incremental pure-VLM grouping for buckets with >8 unique photos (zero vectors!)."""
    # Seed initial groups from the first 6 photos in 1 shot
    groups = await _vlm_partition_small_bucket(
        client, unique_imgs[:6], base_url=base_url, model_name=model_name, brand=brand, model_code=model_code
    )
    cursor = 6
    batch_size = 4
    while cursor < len(unique_imgs):
        batch = unique_imgs[cursor: cursor + batch_size]
        # Keep representative slots bounded to top 8 groups per prompt
        active_groups = groups[:8]
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": f"型号桶：{brand} {model_code}。先看已有标准商品组代表图："}
        ]
        for gi, g in enumerate(active_groups, start=1):
            rep_u = unique_imgs[g["rep_unique_index"]]
            parts.append({"type": "text", "text": f"【已有组 G{gi}：{g.get('variant_label') or '商品组'}】"})
            parts.append({"type": "image_url", "image_url": {"url": rep_u["dataUrl"]}})
        parts.append({"type": "text", "text": "接下来是本批新来的待归组实拍图："})
        for ni, u in enumerate(batch, start=1):
            parts.append({"type": "text", "text": f"【新图 N{ni}】"})
            parts.append({"type": "image_url", "image_url": {"url": u["dataUrl"]}})

        body = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": build_v5_stage3_incremental_prompt()},
                {"role": "user", "content": parts},
            ],
            "temperature": 0.0,
            "max_tokens": 1000,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=150.0)
            resp.raise_for_status()
            parsed = _parse_json_lenient(resp.json()["choices"][0]["message"]["content"])
            assigns = parsed.get("assignments") or []
        except Exception:
            assigns = []

        new_buckets: dict[str, dict[str, Any]] = {}
        assigned_local: set[int] = set()
        for a in assigns:
            try:
                ni = int(a.get("new_index") or 0)
            except Exception:
                continue
            if ni < 1 or ni > len(batch) or ni in assigned_local:
                continue
            assigned_local.add(ni)
            global_idx = cursor + ni - 1
            tgt = str(a.get("assign_to") or "").strip().upper()
            m_g = re.fullmatch(r"G(\d+)", tgt)
            if m_g and 1 <= int(m_g.group(1)) <= len(active_groups):
                active_groups[int(m_g.group(1)) - 1]["unique_indices"].append(global_idx)
            else:
                tag = tgt if tgt.startswith("NEW") else f"NEW_{ni}"
                if tag not in new_buckets:
                    new_buckets[tag] = {
                        "unique_indices": [global_idx],
                        "rep_unique_index": global_idx,
                        "variant_label": str(a.get("variant_label") or "新外观变种").strip()[:40],
                        "reason": str(a.get("reason") or "纯看图识别为新外观组").strip()[:160],
                    }
                else:
                    new_buckets[tag]["unique_indices"].append(global_idx)
        for ni in range(1, len(batch) + 1):
            if ni not in assigned_local:
                global_idx = cursor + ni - 1
                new_buckets[f"FALLBACK_{ni}"] = {
                    "unique_indices": [global_idx],
                    "rep_unique_index": global_idx,
                    "variant_label": "独立外观款",
                    "reason": "兜底独立成组",
                }
        groups.extend(new_buckets.values())
        cursor += batch_size
    return groups


async def run_v5_stage3_pure_vlm_grouping(
    s2_items: list[dict[str, Any]],
    *,
    store: ProductIntelStore,
    profile_id: str,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "Qwen/Qwen4-35B-A3B-FP8",
    concurrency: int = 8,
    progress_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Pure-VLM visual grouping inside every (norm_brand, norm_model) bucket + source-DB multi-value aggregation."""
    # 1. Pre-download 1024px JPEGs & compute byte-exact SHA256 hashes (only skips byte-identical stock photos!)
    dl_sem = asyncio.Semaphore(16)
    img_cache: dict[str, tuple[str | None, str]] = {}

    async def _dl(client: httpx.AsyncClient, it: dict[str, Any]) -> None:
        rid = str(it["recordId"])
        async with dl_sem:
            durl, h, _ = await _load_image_1024_with_hash(client, str(it.get("imageUrl") or ""))
            img_cache[rid] = (durl, h)

    async with httpx.AsyncClient(trust_env=False) as client:
        await asyncio.gather(*[_dl(client, it) for it in s2_items])

        # 2. Persist source records and bucket by (norm_brand, norm_model) [pending models also split by category]
        buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for it in s2_items:
            rid_key = str(it["recordId"])
            _, ih = img_cache.get(rid_key, (None, ""))
            db_src_id = store.v5.upsert_source_record(
                profile_id=profile_id,
                source_dataset=str(it.get("dataset") or "manual"),
                source_record_id=rid_key,
                raw_title=str(it.get("rawTitle") or ""),
                image_url=str(it.get("imageUrl") or ""),
                image_hash=ih,
                bound_fields=it.get("boundFields") or {},
                category=str(it.get("category") or "未分类"),
                brand=str(it.get("brand") or "未知品牌"),
                norm_brand=str(it.get("normBrand") or normalize_brand_for_cache(str(it.get("brand") or ""))),
                raw_model_code=str(it.get("rawModelCode") or ""),
                resolved_model_code=str(it.get("resolvedModelCode") or PENDING_MODEL_CODE),
                model_resolution_source=str(it.get("modelResolutionSource") or "pending_model"),
                model_recovery_note=str(it.get("modelRecoveryNote") or ""),
                candidate_models=list(it.get("candidateModels") or []),
                source_clues=it.get("clues") or {},
                sku_fields=it.get("skuFields") or {},
            )
            it["_dbSourceId"] = db_src_id
            it["_imageHash"] = ih
            nb = str(it.get("normBrand") or normalize_brand_for_cache(str(it.get("brand") or "")) or "unknown")
            nm = str(it.get("normModel") or norm_model_key(str(it.get("resolvedModelCode") or "")))
            # For valid models, group purely by (brand, model) regardless of noisy source category!
            bkey = ("" if nm != PENDING_NORM_MODEL else str(it.get("category") or ""), nb, nm)
            buckets[bkey].append(it)

        # 3. Pure-VLM visual grouping per bucket
        vlm_sem = asyncio.Semaphore(concurrency)
        created_entities: list[dict[str, Any]] = []

        async def _group_bucket(bkey: tuple[str, str, str], members: list[dict[str, Any]]) -> list[dict[str, Any]]:
            _, nb, nm = bkey
            # Split members with valid photo vs imageless members
            with_img = [m for m in members if img_cache.get(str(m["recordId"]), (None, ""))[0]]
            no_img = [m for m in members if not img_cache.get(str(m["recordId"]), (None, ""))[0]]

            # Group byte-identical images together first (exact hash only — zero semantic approximation!)
            by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for m in with_img:
                by_hash[m["_imageHash"]].append(m)
            unique_imgs = [
                {
                    "hash": h,
                    "dataUrl": img_cache[str(ms[0]["recordId"])][0],
                    "members": ms,
                }
                for h, ms in by_hash.items()
            ]

            rep_brand = Counter(str(m.get("brand") or "") for m in members if m.get("brand")).most_common(1)
            brand_disp = rep_brand[0][0] if rep_brand else nb
            rep_mc = Counter(str(m.get("resolvedModelCode") or PENDING_MODEL_CODE) for m in members).most_common(1)
            mc_disp = rep_mc[0][0] if rep_mc else PENDING_MODEL_CODE

            if len(unique_imgs) == 0:
                raw_groups = [{"members": no_img, "rep": no_img[0], "variant_label": "无图记录组", "reason": "该组记录暂无实拍图"}] if no_img else []
            elif len(unique_imgs) == 1:
                all_m = list(unique_imgs[0]["members"]) + no_img
                raw_groups = [{"members": all_m, "rep": unique_imgs[0]["members"][0], "variant_label": "单外观款", "reason": "同型号下图像完全一致或单条记录"}]
            else:
                async with vlm_sem:
                    if len(unique_imgs) <= 8:
                        vgroups = await _vlm_partition_small_bucket(
                            client, unique_imgs, base_url=base_url, model_name=model_name, brand=brand_disp, model_code=mc_disp
                        )
                    else:
                        vgroups = await _vlm_partition_large_bucket(
                            client, unique_imgs, base_url=base_url, model_name=model_name, brand=brand_disp, model_code=mc_disp
                        )
                raw_groups = []
                for vg in vgroups:
                    ms: list[dict[str, Any]] = []
                    for ui in vg["unique_indices"]:
                        ms.extend(unique_imgs[ui]["members"])
                    rep_m = unique_imgs[vg["rep_unique_index"]]["members"][0]
                    raw_groups.append({
                        "members": ms,
                        "rep": rep_m,
                        "variant_label": vg.get("variant_label") or "",
                        "reason": vg.get("reason") or "纯看图一致归组",
                    })
                if no_img:
                    raw_groups.append({"members": no_img, "rep": no_img[0], "variant_label": "无图待核验组", "reason": "无实拍图单独保留"})

            out_ents: list[dict[str, Any]] = []
            for rg in raw_groups:
                ms = rg["members"]
                rep = rg["rep"]
                # Majority category among members (non-"非主品类" preferred)
                cat_votes = Counter(str(m.get("category") or "未分类") for m in ms if m.get("category") and m.get("category") != "非主品类")
                if not cat_votes:
                    cat_votes = Counter(str(m.get("category") or "非主品类") for m in ms)
                cat_disp = cat_votes.most_common(1)[0][0]

                eid = store.v5.create_entity(
                    profile_id=profile_id,
                    category=cat_disp,
                    brand=brand_disp,
                    norm_brand=nb,
                    model_code=mc_disp,
                    variant_label=rg["variant_label"],
                    rep_record_id=str(rep["_dbSourceId"]),
                    rep_image_url=str(rep.get("imageUrl") or ""),
                    source_record_ids=[str(m["_dbSourceId"]) for m in ms],
                    visual_group_reason=rg["reason"],
                )

                # Aggregate ALL source-record attribute clues into initial multi-value, multi-source attributes!
                clue_agg: dict[tuple[str, str], dict[str, Any]] = {}
                for m in ms:
                    ds_lbl = _dataset_label(str(m.get("dataset") or ""))
                    for an, av in (m.get("clues") or {}).items():
                        if not _is_valid_open_attr_name(an) or not _is_valid_open_attr_value(av):
                            continue
                        nv = norm_attr_value_key(an, av)
                        ck = (norm_attr_name_key(an), nv)
                        slot = clue_agg.setdefault(ck, {"attr_name": an, "value": av, "datasets": Counter()})
                        slot["datasets"][ds_lbl] += 1

                for slot in clue_agg.values():
                    srcs = [
                        {"type": "source_db", "label": ds_lbl, "grade": "S", "count": int(cnt)}
                        for ds_lbl, cnt in slot["datasets"].items()
                    ]
                    store.v5.upsert_entity_attr_value(
                        profile_id=profile_id,
                        entity_id=eid,
                        category=cat_disp,
                        attr_name=slot["attr_name"],
                        value=slot["value"],
                        sources=srcs,
                    )

                ent_summary = {
                    "entityId": eid,
                    "category": cat_disp,
                    "brand": brand_disp,
                    "normBrand": nb,
                    "modelCode": mc_disp,
                    "normModel": nm,
                    "variantLabel": rg["variant_label"],
                    "repImageUrl": str(rep.get("imageUrl") or ""),
                    "repDataUrl": img_cache.get(str(rep["recordId"]), (None, ""))[0],
                    "recordCount": len(ms),
                }
                out_ents.append(ent_summary)

            if progress_cb:
                progress_cb(f"  [S3 Bucket] {brand_disp} {mc_disp}: {len(members)} recs ({len(unique_imgs)} uniq imgs) -> {len(out_ents)} entities")
            return out_ents

        nested = await asyncio.gather(*[_group_bucket(bk, ms) for bk, ms in buckets.items()])
        for sub in nested:
            created_entities.extend(sub)
        return created_entities


# ---------------------------------------------------------------------------
# Step 4: Multimodal Photo + Source-DB Open-Schema Enrichment (Sequential Session Reuse!)
# ---------------------------------------------------------------------------


def build_v5_stage4_session_system_prompt(category: str, known_attr_names: list[str]) -> str:
    known_block = (
        "、".join(known_attr_names[:60])
        if known_attr_names
        else "（当前尚无历史属性名，请按简洁通用的中文属性名自由建档，如 系列、性别、主颜色、材质、尺寸等）"
    )
    return f"""你是顶级奢侈品 SKU 开放式建档专家。当前为【第四步：带图开放式联网扩充属性（多轮会话复用模式）】。

你会陆续收到同一型号或同一品牌下的多个「标准商品」（每个标准商品自带【代表实拍图】+【源库汇总线索】）。

核心工作铁律：
1. **带图精准搜索**：仔细看该标准商品的【代表实拍图】，调用 web_search / web_fetch 检索该品牌+型号的官网（A级）或权威第三方商品原页（B级），**精准匹配代表图对应的外观版本**（例如同号下的蓝盘、玫瑰金款、特定配色），绝不把同型号其他配色的页面错误当成这一版！
   - 若同一型号上一轮在当前会话里已经搜过并拿到型号共享硬参数（如表径、机芯型号、防水、包体尺寸），本轮可复用共享参数并重点补查当前外观变种的差异页！
   - 严禁引用 cards.keenable.ai 聚合卡片作为独立来源；严禁未调工具凭记忆编造。
2. **开放式提取，不设固定槽位限制**：把权威网页上所有公开可验证的客观商品属性完整抽出来（包括品牌独有维度，如圈口类型、夜光涂层、中底科技、主副石克拉数、皮质纹理等）。
   - **属性名一致性铁律**：优先复用本会话前文已经用过的属性名，以及本品类【{category}】当前已沉淀属性名表：
     {known_block}
   - 遇到上述清单里没有的新客观维度，请用 2–8 字简洁通用中文命名（单值原子化，不拼斜杠）；绝不提取价格、成色、库存、尺码、物流等交易噪音！
3. **多值多来源共存**：
   - 每个提取出的属性值都必须标明真实出处（grade: A 官网 / B 权威第三方 / C 同款推导，source_title，source_url）。
   - 若权威网页之间自己有分歧（如 A 站写 34mm、B 站写 33mm），**两个值都输出**，分别挂各自的来源！
   - 源库汇总里已经提供了部分线索：如果网页证实与源库一致，照常输出网页来源（系统会自动合并叠加来源）；如果网页未写但源库已有的，无需捏造网页来源。
4. **顺手挑 1–2 张与代表图外观一致的高清参考官图 URL**（必须逐字复制自本轮 tool 返回结果，不要图标/Logo/广告图）。

每轮严格返回合法纯 JSON（无 markdown 围栏；字符串值内严禁出现未转义英文双引号）：
{{
  "evidence_grade": "A|B|C|D",
  "confirmed_category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "variant_label": "更精准的中文外观短标签（6-16字）",
  "verification_note": "简短人话总结查证依据与多源情况",
  "attributes": [
    {{"attr_name": "简洁属性名", "value": "单值", "grade": "A|B|C", "source_title": "来源名", "source_url": "https://..."}}
  ],
  "sources": [
    {{"title": "来源标题", "url": "https://...", "grade": "A|B|C"}}
  ],
  "reference_images": [
    {{"url": "https://...", "page_url": "https://...", "alt": "说明"}}
  ]
}}"""


async def run_v5_stage4_open_enrich_sessions(
    entities: list[dict[str, Any]],
    *,
    store: ProductIntelStore,
    profile_id: str,
    keenable: KeenableClient,
    ref_cache_dir: Path,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "Qwen/Qwen4-35B-A3B-FP8",
    session_concurrency: int = 6,
    max_entities_per_session: int = 6,
    progress_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Sequentially enrich sibling Standard Products inside shared Qwen4 multimodal sessions per (category, brand, model)."""
    # Group entities into sequential session chains:
    # First keep same (category, normBrand, normModel) together, then pack within same (category, normBrand) up to max_entities_per_session!
    by_brand: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for e in entities:
        by_brand[(str(e["category"]), str(e["normBrand"]))].append(e)

    session_batches: list[list[dict[str, Any]]] = []
    for (cat, nb), elist in sorted(by_brand.items()):
        # Sort so identical normModel entities are strictly adjacent inside the same session!
        elist.sort(key=lambda x: (1 if x["normModel"] == PENDING_NORM_MODEL else 0, x["normModel"], -int(x.get("recordCount") or 1)))
        cur: list[dict[str, Any]] = []
        for e in elist:
            if cur and (len(cur) >= max_entities_per_session):
                session_batches.append(cur)
                cur = []
            cur.append(e)
        if cur:
            session_batches.append(cur)

    sem = asyncio.Semaphore(session_concurrency)
    results_out: list[dict[str, Any]] = []

    async def _run_session_chain(batch_idx: int, chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cat = str(chain[0]["category"])
        known_names = store.v5.list_category_canonical_attr_names(profile_id, cat)
        session_id = f"sess_{batch_idx:03d}_{cat}"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_v5_stage4_session_system_prompt(cat, known_names)}
        ]
        chain_out: list[dict[str, Any]] = []
        searched_models_in_session: set[str] = set()

        async with sem, httpx.AsyncClient(trust_env=False) as client:
            for turn_idx, ent in enumerate(chain):
                t0 = time.perf_counter()
                eid = str(ent["entityId"])
                detail = store.v5.get_entity_detail(eid)
                if not detail:
                    continue

                # Roll session if message context grows too large (>34K text chars)
                est_chars = sum(len(str(m.get("content") or "")) for m in messages if m.get("role") != "user")
                if turn_idx > 0 and est_chars > 34000:
                    known_names = store.v5.list_category_canonical_attr_names(profile_id, cat)
                    messages = [{"role": "system", "content": build_v5_stage4_session_system_prompt(cat, known_names)}]
                    searched_models_in_session.clear()

                # Build compact aggregated source-DB clues table for this Standard Product
                src_clues_summary = {
                    a["attrName"]: [
                        f"{v['value']}（{'、'.join(s['label'] + (f'×{s[\"count\"]}' if int(s.get('count',1))>1 else '') for s in v['sources'])}）"
                        for v in a["values"]
                    ]
                    for a in detail.get("attributes") or []
                }
                rep_durl = ent.get("repDataUrl")
                if not rep_durl and detail.get("repImageUrl"):
                    rep_durl, _, _ = await _load_image_1024_with_hash(client, detail["repImageUrl"])

                is_pending = detail["isPendingModel"]
                nm = detail["normModel"]
                model_already_searched = (not is_pending) and (nm in searched_models_in_session)

                user_parts: list[dict[str, Any]] = []
                if rep_durl:
                    user_parts.append({"type": "text", "text": f"【本轮标准商品代表实拍图：{detail['brand']} {detail['modelCode']} ({detail['variantLabel']})】"})
                    user_parts.append({"type": "image_url", "image_url": {"url": rep_durl}})
                reuse_hint = (
                    "提示：同型号刚在本会话上一轮联网查证过，可直接复用共享硬参数，并按需补充当前代表图外观变种的差异资料。"
                    if model_already_searched
                    else ("提示：该商品型号待定，请结合代表图与源库线索尝试搜索权威资料；若无法确认准确款，标 D 并仅保留可靠信息。"
                          if is_pending
                          else "请先调用 web_search / web_fetch 检索该品牌+完整型号的官网或权威原页，结合代表图精准提取本版本全部可验证客观属性。")
                )
                user_parts.append({
                    "type": "text",
                    "text": (
                        f"品类：{detail['category']}\n"
                        f"品牌：{detail['brand']}\n"
                        f"型号：{detail['modelCode']}\n"
                        f"视觉组标签：{detail['variantLabel']}\n"
                        f"旗下归并源记录数：{detail['sourceRecordCount']}\n"
                        f"源库聚合线索（多表频次，仅供参考与融合，官网权威优先）：{json.dumps(src_clues_summary, ensure_ascii=False)}\n"
                        f"{reuse_hint}"
                    ),
                })

                messages.append({"role": "user", "content": user_parts})
                try:
                    raw_text, tc_cnt, exact_urls, md_imgs, fetched_pages = await _run_qwen_tool_turn(
                        client, keenable, messages, base_url=base_url, model_name=model_name, max_rounds=6, max_tokens=2600
                    )
                    # Guardrail: if valid model wasn't searched before AND model answered with 0 tool calls, retry once forcing search!
                    if (not is_pending) and (not model_already_searched) and tc_cnt == 0:
                        messages.append({
                            "role": "user",
                            "content": "你刚才没有调用 web_search/web_fetch，严禁凭记忆作答！请立即调用 web_search 搜索该品牌+型号并输出合法 JSON。",
                        })
                        raw_text, tc2, u2, m2, f2 = await _run_qwen_tool_turn(
                            client, keenable, messages, base_url=base_url, model_name=model_name, max_rounds=5, max_tokens=2600
                        )
                        tc_cnt += tc2
                        exact_urls |= u2
                        md_imgs.extend(m2)
                        fetched_pages.extend(f2)

                    parsed = _parse_json_lenient(raw_text)
                    grade = str(parsed.get("evidence_grade") or "D").strip().upper()
                    if grade not in ("A", "B", "C", "D"):
                        grade = "D"
                    if tc_cnt == 0 and not model_already_searched:
                        grade = "D"

                    # Filter sources (ban cards.keenable.ai)
                    clean_sources = []
                    for s in (parsed.get("sources") or []):
                        if not isinstance(s, dict):
                            continue
                        u = str(s.get("url") or "").strip()
                        if not u.startswith("http") or is_banned_aggregator(u):
                            continue
                        sg = str(s.get("grade") or grade).strip().upper()
                        clean_sources.append({
                            "title": str(s.get("title") or get_domain(u)).strip()[:140],
                            "url": u,
                            "grade": sg if sg in ("A", "B", "C") else grade,
                        })
                    if not clean_sources and grade in ("A", "B", "C") and not model_already_searched:
                        grade = "D"

                    if grade in ("A", "B", "C") and not is_pending:
                        searched_models_in_session.add(nm)

                    eff_cat = str(parsed.get("confirmed_category") or detail["category"]).strip() or detail["category"]
                    new_vlabel = str(parsed.get("variant_label") or detail["variantLabel"]).strip()[:40]
                    note = str(parsed.get("verification_note") or "").strip()

                    # Persist open-schema attributes with per-value source provenance!
                    added_attrs = 0
                    if grade in ("A", "B", "C"):
                        for a in (parsed.get("attributes") or []):
                            if not isinstance(a, dict):
                                continue
                            an = str(a.get("attr_name") or "").strip()
                            av = str(a.get("value") or "").strip()
                            if not _is_valid_open_attr_name(an) or not _is_valid_open_attr_value(av):
                                continue
                            ag = str(a.get("grade") or grade).strip().upper()
                            if ag not in ("A", "B", "C"):
                                ag = grade
                            su = str(a.get("source_url") or "").strip()
                            if su and is_banned_aggregator(su):
                                continue
                            st = str(a.get("source_title") or (get_domain(su) if su else ("官网" if ag == "A" else "权威渠道"))).strip()[:80]
                            stype = "official_web" if ag == "A" else ("auth_web" if ag == "B" else "derived_web")
                            store.v5.upsert_entity_attr_value(
                                profile_id=profile_id,
                                entity_id=eid,
                                category=eff_cat,
                                attr_name=an,
                                value=av,
                                sources=[{"type": stype, "label": st, "grade": ag, "url": su}],
                            )
                            added_attrs += 1

                    # Reference image caching (model picks from exact tool URLs + og:image fallback on A/B!)
                    ref_cands: list[dict[str, str]] = []
                    seen_u: set[str] = set()
                    if grade in ("A", "B"):
                        for r in (parsed.get("reference_images") or []):
                            u = str(r.get("url") if isinstance(r, dict) else r or "").strip().rstrip(".,;:")
                            if not u or u in seen_u or is_junk_image_url(u) or is_banned_aggregator(u):
                                continue
                            if exact_urls and (u not in exact_urls and u.replace("&", "&amp;") not in exact_urls):
                                continue
                            seen_u.add(u)
                            ref_cands.append({
                                "url": u,
                                "page_url": str(r.get("page_url") or "").strip() if isinstance(r, dict) else "",
                                "alt": str(r.get("alt") or "").strip()[:100] if isinstance(r, dict) else "",
                                "pickedBy": "model",
                            })
                        if not ref_cands:
                            # Fallback 1: markdown images from tool outputs
                            for alt, u in md_imgs[:8]:
                                if u not in seen_u and not is_junk_image_url(u) and not is_banned_aggregator(u):
                                    seen_u.add(u)
                                    ref_cands.append({"url": u, "page_url": "", "alt": alt[:80], "pickedBy": "md_fallback"})
                                    if len(ref_cands) >= 3:
                                        break
                        if not ref_cands:
                            # Fallback 2: og:image / JSON-LD from cited A/B source pages!
                            page_urls = [s["url"] for s in clean_sources] + fetched_pages
                            ref_cands = await _fetch_og_image_fallback(client, page_urls)

                    val_refs, _ = await validate_and_cache_ref_images(client, ref_cands, ref_cache_dir)
                    store.v5.update_entity_enrichment_meta(
                        eid,
                        category=eff_cat,
                        variant_label=new_vlabel,
                        evidence_grade=grade,
                        ref_images=val_refs,
                        search_sources=clean_sources,
                        search_note=note,
                        session_batch_id=session_id,
                    )
                    res_item = {
                        "entityId": eid,
                        "brand": detail["brand"],
                        "modelCode": detail["modelCode"],
                        "grade": grade,
                        "addedAttrs": added_attrs,
                        "refImgs": len(val_refs),
                        "toolCalls": tc_cnt,
                        "sessionReused": turn_idx > 0,
                        "latencySec": round(time.perf_counter() - t0, 2),
                    }
                    chain_out.append(res_item)
                    if progress_cb:
                        progress_cb(
                            f"  [S4 {session_id} T{turn_idx+1}/{len(chain)}] [{grade}] {detail['brand']} {detail['modelCode']} "
                            f"({new_vlabel[:14]}) +{added_attrs}attrs refs={len(val_refs)} tools={tc_cnt} {res_item['latencySec']:.1f}s"
                        )
                except Exception as exc:
                    store.v5.update_entity_enrichment_meta(eid, search_note=f"搜索扩充异常：{str(exc)[:140]}", session_batch_id=session_id)
                    chain_out.append({"entityId": eid, "grade": "D", "error": str(exc)[:140]})
        return chain_out

    nested = await asyncio.gather(*[_run_session_chain(i, ch) for i, ch in enumerate(session_batches, start=1)])
    for sub in nested:
        results_out.extend(sub)
    return results_out


# ---------------------------------------------------------------------------
# Step 5: Clean Independent Vision Referee
# ---------------------------------------------------------------------------


def build_v5_stage5_referee_prompt() -> str:
    return """你是独立、客观的奢侈品多模态看图裁判。当前为【第五步：独立看图推荐、矛盾巡检与缺失外观补充】。
你不参与前面的网页搜索，只根据【图1：标准商品代表实拍图】（及可选参考官图）和【当前属性及多来源候选值表】，独立完成三件事：

1. **多值推荐（multi_value_recommendations）**：
   - **只针对候选值数量 ≥ 2 的属性项**逐一处理！单值一致的属性不要放这里。
   - 若该属性**肉眼可判**（如主颜色、表盘颜色、表带颜色/材质、表圈样式、时标、指针、五金颜色、图案、鞋跟类型、版型、领型、袖长、开合方式等），设 visually_observable=true，从现有候选值里选出最符合图1的 recommended_value，写一句人话 reason；
   - 若该属性**肉眼无法准确测量或鉴别**（如表径 33mm vs 34mm、厚度、动力储备、机芯型号、防水深度、纤维百分比、产地、18K纯度、真鳄鱼皮 vs 压花牛皮），必须诚实设 visually_observable=false、recommended_value=""，在 reason 中写清肉眼不可测。

2. **全量矛盾新增（contradiction_additions）**：
   - 巡检**所有现有属性项（包括原本只有 1 个值的属性！）**。
   - 只要图1肉眼清清楚楚看到的特征，与该属性现有全部候选值**存在实质矛盾**（例如所有文字都写黑色/银扣，但图1明确是深蓝/金扣；或者表壳写了精钢但图1明确是精钢+玫瑰金间金），就输出一条矛盾新增项，给出图1真实所见的新值 vision_value 与简短理由！
   - 若仅仅是同义词/表述略细（如「蓝色」vs「深蓝色」、「白色」vs「银白色」），不要误报矛盾！

3. **明显缺失外观补充（missing_supplements）**：
   - 仅当某个图1肉眼一眼可见的基础外观属性（如主颜色、表盘颜色、图案、袖长、领型、鞋跟类型、开合方式、五金颜色、表带颜色等）在当前属性表里**完全缺失**时，才补充该项（严禁脑补尺寸数字、产地、机芯、纤维比例、贵金属纯度等肉眼不可测项）。

严格返回合法纯 JSON（无 markdown 围栏；字符串值内严禁出现未转义英文双引号）：
{
  "vision_summary": "一句话客观描述图1主体的关键外观",
  "vision_audit_note": "一句话总结看图裁决结果",
  "multi_value_recommendations": [
    {"attr_name": "属性名", "visually_observable": true, "recommended_value": "现有候选值之一或空", "reason": "简短人话依据"}
  ],
  "contradiction_additions": [
    {"attr_name": "属性名", "vision_value": "图1真实所见新值", "reason": "为何与现有值矛盾"}
  ],
  "missing_supplements": [
    {"attr_name": "缺失的外观属性名", "value": "图1所见值", "reason": "简短依据"}
  ]
}"""


async def run_v5_stage5_vision_referee(
    entity_ids: list[str],
    *,
    store: ProductIntelStore,
    profile_id: str,
    ref_cache_dir: Path,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "Qwen/Qwen4-35B-A3B-FP8",
    concurrency: int = 12,
    progress_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    sys_prompt = build_v5_stage5_referee_prompt()
    sem = asyncio.Semaphore(concurrency)

    async def _one(client: httpx.AsyncClient, eid: str) -> dict[str, Any]:
        detail = store.v5.get_entity_detail(eid)
        if not detail or not detail.get("repImageUrl"):
            return {"entityId": eid, "status": "skipped_no_image"}

        durl, _, _ = await _load_image_1024_with_hash(client, detail["repImageUrl"])
        if not durl:
            return {"entityId": eid, "status": "image_failed"}

        # Format current multi-value attributes cleanly
        multi_attrs = []
        single_attrs = []
        for a in detail.get("attributes") or []:
            vals = [f"{v['value']}({'+'.join(s['label'] for s in v['sources'][:3])})" for v in a["values"]]
            if len(a["values"]) >= 2:
                multi_attrs.append({"attr_name": a["attrName"], "candidates": vals})
            else:
                single_attrs.append({"attr_name": a["attrName"], "value": vals[0] if vals else ""})

        parts: list[dict[str, Any]] = [
            {"type": "text", "text": "【图1：标准商品代表实拍图】"},
            {"type": "image_url", "image_url": {"url": durl}},
        ]
        # Optionally attach 1 cached reference official photo for extra visual certainty
        for rf in (detail.get("refImages") or [])[:1]:
            fn = str(rf.get("filename") or "")
            rp = ref_cache_dir / fn if fn else None
            if rp and rp.exists():
                rb64 = base64.b64encode(rp.read_bytes()).decode("ascii")
                parts.append({"type": "text", "text": f"【图2：来源参考官图（{rf.get('domain') or ''}）】"})
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{rb64}"}})

        parts.append({
            "type": "text",
            "text": (
                f"标准商品：{detail['category']} / {detail['brand']} / {detail['modelCode']}（{detail['variantLabel']}）\n"
                f"【需看图选推荐的多值属性（共 {len(multi_attrs)} 项）】：{json.dumps(multi_attrs, ensure_ascii=False)}\n"
                f"【现有单值属性（请巡检是否有明显与图1矛盾的）】：{json.dumps(single_attrs, ensure_ascii=False)}\n"
                "请严格按三项规则返回纯 JSON。"
            ),
        })

        t0 = time.perf_counter()
        async with sem:
            parsed = None
            last_err = ""
            for temp in (0.0, 0.2):
                try:
                    body = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": parts},
                        ],
                        "temperature": temp,
                        "max_tokens": 2000,
                        "response_format": {"type": "json_object"},
                        "chat_template_kwargs": {"enable_thinking": False},
                    }
                    resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=150.0)
                    resp.raise_for_status()
                    parsed = _parse_json_lenient(resp.json()["choices"][0]["message"]["content"])
                    break
                except Exception as exc:
                    last_err = str(exc)[:160]
            if parsed is None:
                return {"entityId": eid, "status": "error", "error": last_err}

            mrecs = [x for x in (parsed.get("multi_value_recommendations") or []) if isinstance(x, dict)]
            contras = [x for x in (parsed.get("contradiction_additions") or []) if isinstance(x, dict)]
            sups = [
                x for x in (parsed.get("missing_supplements") or [])
                if isinstance(x, dict) and _is_valid_open_attr_name(str(x.get("attr_name") or "")) and _is_valid_open_attr_value(str(x.get("value") or ""))
            ]
            store.v5.apply_vision_referee(
                profile_id=profile_id,
                entity_id=eid,
                category=detail["category"],
                vision_summary=str(parsed.get("vision_summary") or "").strip(),
                vision_audit_note=str(parsed.get("vision_audit_note") or "").strip(),
                multi_value_recommendations=mrecs,
                contradiction_additions=contras,
                missing_supplements=sups,
            )
            res = {
                "entityId": eid,
                "status": "ok",
                "multiRecs": len(mrecs),
                "contradictions": len(contras),
                "supplements": len(sups),
                "latencySec": round(time.perf_counter() - t0, 2),
            }
            if progress_cb:
                progress_cb(
                    f"  [S5 Vision] {detail['brand']} {detail['modelCode']} ({detail['variantLabel'][:12]}) "
                    f"multiRecs={len(mrecs)} contras={len(contras)} sups={len(sups)} {res['latencySec']:.1f}s"
                )
            return res

    async with httpx.AsyncClient(trust_env=False) as client:
        return list(await asyncio.gather(*[_one(client, eid) for eid in entity_ids]))
