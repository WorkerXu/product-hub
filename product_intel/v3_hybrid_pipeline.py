"""Production 4-Stage Hybrid Luxury Product Intelligence Pipeline (v3).

Stage 1: WeMM-Ecom-35B-A3B-FP8 pure-text extraction + blind debiased search query (brand + model_code only).
Stage 2: Model-level Search Cache + Qwen4-35B-A3B-FP8 + isolated dsh + Keenable web verification
         + hard tool_result>=1 retry guardrail + anti-aggregator filter + 3-layer reference image caching.
Stage 3: Qwen4-35B-A3B-FP8 mandatory 1024px dual-image triangular vision audit & true-conflict adjudication
         (with D-grade isolation and watch-head strap policy).
Stage 4: Strict Option-A 5-gate evaluation (red & yellow both require human review) + field-level audit cards.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from PIL import Image, ImageStat

from product_intel.v4_single_pass_vlm import (
    BANNED_IMAGE_ONLY,
    PLACEHOLDER_NOISE,
    SINGLE_PASS_ATTR_LABELS,
    SINGLE_PASS_CATEGORY_SCHEMA,
    _parse_json_lenient,
    fetch_image_for_single_pass,
)

PIPELINE_VERSION = "v3_hybrid"

KEY_ALIASES: dict[str, str] = {
    "gender": "sex",
    "case_diameter": "case_diameter_mm",
    "case_thickness": "case_thickness_mm",
    "lug_width": "lug_width_mm",
    "strap_width": "strap_width_mm",
    "jewels": "jewel_count",
    "length": "length_cm",
    "height": "height_cm",
    "depth": "depth_cm",
    "strap_drop": "strap_drop_cm",
    "chain_length": "chain_length_cm",
    "motif_length": "motif_length_mm",
    "motif_width": "motif_width_mm",
    "chest": "chest_cm",
    "garment_length": "garment_length_cm",
    "shoulder_width": "shoulder_width_cm",
    "sleeve_length": "sleeve_length_cm",
    "crystal": "crystal_material",
}

ALL_SCHEMAS_COMPACT = "\n".join(
    f"- {c}: " + "、".join(f"{lbl}({code})" for code, lbl in attrs)
    for c, attrs in SINGLE_PASS_CATEGORY_SCHEMA.items()
)

NOISY_MODEL_PATTERNS = (
    "编码款",
    "无货号",
    "无型号",
    "未知",
    "暂无",
    "不详",
    "常规款",
    "经典款",
    "基础款",
    "n/a",
    "none",
    "null",
    "unknown",
)

JUNK_URL_TOKENS = (
    ".svg",
    ".ico",
    ".gif",
    "favicon",
    "logo",
    "/icons/",
    "/icon/",
    "_icon",
    "-icon",
    "/flag/",
    "flags/",
    "sprite",
    "avatar",
    "placeholder",
    "1x1",
    "pixel",
    "spinner",
    "loading",
    "trustpilot",
    "payment",
    "visa",
    "mastercard",
    "/placements/",
    "/hero/women",
    "/hero/men",
    "/hero/living",
    "location-dot",
    "banner",
)

BANNED_AGGREGATOR_DOMAINS = (
    "cards.keenable.ai",
)

TINY_DIM_RE = re.compile(r"(?:/|[_=-])(\d{2,3})x(\d{2,3})(?:/|[._&?]|$)", re.I)
MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
ANY_IMG_RE = re.compile(r"https?://[^\s\)\"'\<\>\\]+?\.(?:jpg|jpeg|png|webp)(?:\?[^\s\)\"'\<\>\\]*)?", re.I)

# Hard unobservable / identity-critical specs -> contradiction classified as RED
HARD_DIM_CODES = {"length_cm", "height_cm", "depth_cm", "case_diameter_mm", "case_thickness_mm"}
HARD_SPEC_CODES = {
    "movement_type",
    "movement_model",
    "metal_purity",
    "fiber_composition",
    "water_resistance",
    "gemstone_carat",
    "gemstone_count",
    "power_reserve",
    "frequency",
}
SKU_LEVEL_LOCKED_CODES = {
    "size",
    "ring_size",
    "insole_length_cm",
    "insole_width_cm",
    "chest_cm",
    "garment_length_cm",
    "shoulder_width_cm",
    "sleeve_length_cm",
}


def get_domain(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
        return host.removeprefix("www.")
    except Exception:
        return ""


def is_banned_aggregator(url: str) -> bool:
    dom = get_domain(url)
    return any(dom == b or dom.endswith("." + b) for b in BANNED_AGGREGATOR_DOMAINS)


def is_junk_image_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return True
    low = u.lower()
    if any(tok in low for tok in JUNK_URL_TOKENS):
        return True
    m = TINY_DIM_RE.search(low)
    if m and max(int(m.group(1)), int(m.group(2))) <= 140:
        return True
    return False


def normalize_download_url(url: str) -> str:
    u = (url or "").strip()
    if "/_next/image?" in u:
        qs = parse_qs(urlparse(u).query)
        inner = (qs.get("url") or [""])[0]
        if inner:
            inner = unquote(inner)
            if inner.startswith("http"):
                u = inner
    u = re.sub(r"([?&])width=(?:[1-9]\d|1\d\d)(&|$)", r"\g<1>width=800\2", u)
    u = re.sub(r"(x-oss-process=image/resize,s_)(?:[1-9]\d|1\d\d)\b", r"\g<1>800", u)
    u = re.sub(r"([?&])w=(?:2560|3840|4096)(&|$)", r"\g<1>w=1000\2", u)
    return u


def is_valid_model_code(model_code: str) -> bool:
    mc = (model_code or "").strip()
    if not mc:
        return False
    low = mc.lower()
    if any(tok in low for tok in NOISY_MODEL_PATTERNS):
        return False
    # Must contain at least 3 ASCII alphanumeric chars and at least 1 digit
    alnum = re.findall(r"[A-Za-z0-9]", mc)
    if len(alnum) < 4 or not any(c.isdigit() for c in alnum):
        return False
    # Reject pure CJK descriptive text with tiny stray numbers like "38码" or "2023款"
    cjk = re.findall(r"[\u4e00-\u9fff]", mc)
    if len(cjk) >= 2 and len(alnum) <= 4:
        return False
    return True


import unicodedata

def _strip_accents(s: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))


def normalize_brand_for_cache(brand: str) -> str:
    raw = _strip_accents((brand or "").strip())
    if not raw:
        return ""
    alias = {
        "jaeger": "jaegerlecoultre",
        "jaegerlecoultre": "jaegerlecoultre",
        "积家": "jaegerlecoultre",
        "浪琴": "longines",
        "劳力士": "rolex",
        "帝舵": "tudor",
        "天梭": "tissot",
        "卡地亚": "cartier",
        "爱彼": "audemarspiguet",
        "路易威登": "louisvuitton",
        "lv": "louisvuitton",
        "真力时": "zenith",
        "雅克德罗": "jaquetdroz",
        "宝珀": "blancpain",
        "欧米茄": "omega",
        "爱马仕": "hermes",
        "普拉达": "prada",
        "古驰": "gucci",
        "香奈儿": "chanel",
        "迪奥": "dior",
        "巴黎世家": "balenciaga",
        "芬迪": "fendi",
        "罗意威": "loewe",
        "圣罗兰": "saintlaurent",
        "yvessaintlaurent": "saintlaurent",
        "ysl": "saintlaurent",
        "蔻驰": "coach",
        "思琳": "celine",
        "赛琳": "celine",
        "葆蝶家": "bottegaveneta",
        "华伦天奴": "valentino",
        "范思哲": "versace",
        "蒂芙尼": "tiffany",
        "tiffanyco": "tiffany",
        "萧邦": "chopard",
        "斐登": "fred",
        "伯爵": "piaget",
        "尚美": "chaumet",
        "尚美巴黎": "chaumet",
        "布契拉提": "buccellati",
        "纪梵希": "givenchy",
        "缪缪": "miumiu",
        "盟可睐": "moncler",
        "日默瓦": "rimowa",
        "卡西欧": "casio",
        "精工": "seiko",
        "东方双狮": "orient",
        "雷达": "rado",
        "泰格豪雅": "tagheuer",
        "豪雅": "tagheuer",
        "名士": "baumemercier",
        "名士表": "baumemercier",
        "万国": "iwc",
        "万国表": "iwc",
        "波尔": "ball",
        "戈雅": "goyard",
        "博柏利": "burberry",
        "巴宝莉": "burberry",
        "宝格丽": "bvlgari",
        "bulgari": "bvlgari",
        "宝诗龙": "boucheron",
        "梵克雅宝": "vancleefarpels",
        "亚历山大麦昆": "alexandermcqueen",
        "麦昆": "alexandermcqueen",
        "亚历山大王": "alexanderwang",
        "周仰杰": "jimmychoo",
        "加拿大鹅": "canadagoose",
        "阿玛尼": "giorgioarmani",
        "万宝龙": "montblanc",
        "迈克科尔斯": "michaelkors",
    }
    # Split on slashes and parentheses so "东方双狮（ORIENT）" and "雷达 (Rado)" resolve to the exact same canonical token
    parts = [p.strip() for p in re.split(r"[/|｜()（）\[\]【】]", raw) if p.strip()]
    # Prefer any token that maps cleanly via alias or has ASCII letters
    for p in parts:
        np = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", p.lower())
        if np in alias:
            return alias[np]
    en_parts = [p for p in parts if re.search(r"[A-Za-z]", p)]
    chosen = en_parts[0] if en_parts else (parts[0] if parts else raw)
    norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", chosen.lower())
    return alias.get(norm, norm)


def normalize_cache_key(brand: str, model_code: str) -> str:
    nb = normalize_brand_for_cache(brand)
    nm = re.sub(r"[^A-Za-z0-9]", "", (model_code or "").strip()).upper()
    if not nb or not nm:
        return ""
    return f"{nb}::{nm}"


def build_pure_search_query(brand: str, model_code: str) -> str:
    """Pure blind debiased query: brand + original model_code ONLY (zero series, zero color)."""
    b = (brand or "").strip()
    m = (model_code or "").strip()
    if b and m:
        return f"{b} {m}"
    return m or b


# ---------------------------------------------------------------------------
# Deterministic Stage 1 vs Stage 2 Diff & Classification
# ---------------------------------------------------------------------------


def _norm_text_for_eq(val: str) -> str:
    s = _strip_accents((val or "").strip()).lower()
    s = re.sub(r"[\s\-_/·・•（）()【】\[\],，。.;；:：™®©]", "", s)
    return s


def _extract_first_float(val: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?", str(val or ""))
    return float(m.group(0)) if m else None


def _canon_movement_type(val: str) -> str:
    n = _norm_text_for_eq(val)
    if any(k in n for k in ("太阳能", "光动能", "solar", "ecodrive")):
        return "solar"
    if any(k in n for k in ("人动电能", "kinetic", "springdrive")):
        return n
    if n in ("自动机械", "自动机械机芯", "自动上链", "自动上链机芯", "自动上链机械", "自动上链机械机芯", "automatic", "机械自动"):
        return "automatic"
    if n in ("手动机械", "手动机械机芯", "手动上链", "手动上链机芯", "手动上链机械", "手动上链机械机芯", "manual"):
        return "manual"
    if n in ("石英", "石英机芯", "quartz"):
        return "quartz"
    return n


def _canon_watch_metal(val: str) -> str:
    n = _norm_text_for_eq(val)
    n = n.replace("精钢", "不锈钢").replace("316l不锈钢", "不锈钢").replace("蚝式钢", "不锈钢")
    n = re.sub(r"18ct", "18k", n)
    if "sedna" in n and "18k" in n and "金" in n:
        return "18ksedna金"
    return n


def _is_trivial_equivalent(code: str, v1: str, v2: str) -> bool:
    if not v1 or not v2:
        return True
    n1 = _norm_text_for_eq(v1)
    n2 = _norm_text_for_eq(v2)
    if n1 == n2:
        return True
    if code == "brand":
        return normalize_brand_for_cache(v1) == normalize_brand_for_cache(v2)
    if code == "model_code":
        c1 = re.sub(r"[^A-Za-z0-9]", "", v1).upper()
        c2 = re.sub(r"[^A-Za-z0-9]", "", v2).upper()
        if c1 == c2:
            return True
        # Cartier CR prefix normalization
        if c2 == "CR" + c1 or c1 == "CR" + c2:
            return True
        return False
    if code == "movement_type":
        return _canon_movement_type(v1) == _canon_movement_type(v2)
    if code in ("case_material", "bezel_material", "crown_material", "buckle_material", "main_material"):
        if _canon_watch_metal(v1) == _canon_watch_metal(v2):
            return True
    if code == "series":
        # Treat pure bilingual translation expansion (e.g. "蚝式恒动" == "蚝式恒动（Oyster Perpetual）" or "卡雷拉/卡莱拉" == "Carrera（卡莱拉）") as equivalent
        t1 = {_norm_text_for_eq(p) for p in re.split(r"[/|｜()（）]", v1) if len(_norm_text_for_eq(p)) >= 2}
        t2 = {_norm_text_for_eq(p) for p in re.split(r"[/|｜()（）]", v2) if len(_norm_text_for_eq(p)) >= 2}
        if t1 and t2 and (t1 & t2):
            return True
    if code == "sex":
        def _sex_norm(x: str) -> str:
            if any(k in x for k in ("中性", "男女", "通用")):
                return "unisex"
            if "女" in x:
                return "female"
            if "男" in x:
                return "male"
            return x
        return _sex_norm(v1) == _sex_norm(v2)
    if code in ("case_diameter_mm", "case_thickness_mm", "lug_width_mm", "strap_width_mm", "length_cm", "height_cm", "depth_cm", "strap_drop_cm", "heel_height"):
        f1 = _extract_first_float(v1)
        f2 = _extract_first_float(v2)
        if f1 is not None and f2 is not None:
            tol = 1.0 if code.endswith("_mm") else 1.2
            if abs(f1 - f2) <= tol:
                return True
    if code == "water_resistance":
        f1 = _extract_first_float(v1)
        f2 = _extract_first_float(v2)
        if f1 is not None and f2 is not None and abs(f1 - f2) < 1.0:
            return True
    if code == "metal_purity":
        p1 = "750" if ("18k" in n1 or "750" in n1) else ("950" if "950" in n1 else n1)
        p2 = "750" if ("18k" in n2 or "750" in n2) else ("950" if "950" in n2 else n2)
        return p1 == p2
    # Bilingual containment like "翻转" in "翻转腕表（Reverso）" or "蓝宝石" in "蓝宝石水晶玻璃"
    if len(n1) >= 2 and (n1 in n2 or n2 in n1):
        # Do NOT treat contradictory color/material substrings as trivial (e.g. "银" vs "玫瑰金", "黑" vs "黑白")
        if code not in ("color", "dial_color", "strap_color", "case_color", "hardware_color", "metal_color", "exterior_material", "main_fabric", "upper_material", "series"):
            return True
    return False


def compute_s1_s2_diffs(
    s1_category: str,
    s1_attrs: Mapping[str, str],
    s2_category: str,
    s2_attrs: Mapping[str, str],
    s2_grade: str,
) -> list[dict[str, Any]]:
    """Deterministically compute all Stage 1 vs Stage 2 attribute discrepancies and classify severity (red/yellow).

    Red  = hard identity/dimension/category/unobservable-spec contradiction.
    Yellow = appearance/series/material/wording discrepancy (strict Option A still holds for review!).
    """
    if s2_grade == "D":
        return []

    diffs: list[dict[str, Any]] = []
    label_map = SINGLE_PASS_ATTR_LABELS

    if s1_category and s2_category and s1_category != s2_category:
        diffs.append({
            "attr": "category",
            "label": "品类",
            "severity": "red",
            "stage1": s1_category,
            "stage2": s2_category,
            "reason": f"源库归类「{s1_category}」与网页核验品类「{s2_category}」不一致",
        })
        if s2_category == "非主品类":
            return diffs

    # Check bag 3-axis permutation first (e.g. 11.5x11x20 vs 20x11x11.5 is axis-order swap = yellow, whereas 18x11x6.5 vs 11.5x9.5x1.7 is RED size mismatch!)
    bag_dims = ("length_cm", "height_cm", "depth_cm")
    s1_dim_nums = {c: _extract_first_float(s1_attrs.get(c, "")) for c in bag_dims}
    s2_dim_nums = {c: _extract_first_float(s2_attrs.get(c, "")) for c in bag_dims}
    s1_dim_vals = sorted([v for v in s1_dim_nums.values() if v is not None])
    s2_dim_vals = sorted([v for v in s2_dim_nums.values() if v is not None])
    is_pure_axis_swap = (
        len(s1_dim_vals) == 3
        and len(s2_dim_vals) == 3
        and all(abs(a - b) <= 1.8 for a, b in zip(s1_dim_vals, s2_dim_vals))
    )

    for code, v1_raw in s1_attrs.items():
        if code in SKU_LEVEL_LOCKED_CODES:
            continue
        v1 = str(v1_raw or "").strip()
        v2 = str(s2_attrs.get(code) or "").strip()
        if not v1 or not v2:
            continue
        if _is_trivial_equivalent(code, v1, v2):
            continue

        severity = "yellow"
        reason = f"源库「{v1}」与网页查证「{v2}」存在差异"

        if code in bag_dims:
            f1, f2 = s1_dim_nums.get(code), s2_dim_nums.get(code)
            if is_pure_axis_swap:
                severity = "yellow"
                reason = "源库长高厚顺序疑似写反，与查证尺寸轴序不同"
            elif f1 is not None and f2 is not None and abs(f1 - f2) >= 3.5:
                severity = "red"
                reason = f"尺寸差值达 {abs(f1 - f2):.1f}cm，疑似同款不同尺寸规格"
        elif code == "case_diameter_mm":
            f1, f2 = _extract_first_float(v1), _extract_first_float(v2)
            if f1 is not None and f2 is not None and abs(f1 - f2) >= 2.5:
                severity = "red"
                reason = f"表径差值达 {abs(f1 - f2):.1f}mm，疑似同系列不同表径规格"
        elif code == "case_thickness_mm":
            f1, f2 = _extract_first_float(v1), _extract_first_float(v2)
            if f1 is not None and f2 is not None and abs(f1 - f2) >= 2.0:
                severity = "red"
                reason = f"表壳厚度差值达 {abs(f1 - f2):.1f}mm"
        elif code in HARD_SPEC_CODES:
            severity = "red"
            reason = f"硬参数冲突：源库「{v1}」对查证「{v2}」"
        elif code in ("case_material", "main_material"):
            # Precious metal vs steel/ceramic mismatch is red
            if any(m in v1 for m in ("金", "铂", "钛", "钢")) and any(m in v2 for m in ("金", "铂", "钛", "钢")):
                n1, n2 = _norm_text_for_eq(v1), _norm_text_for_eq(v2)
                if not (n1 in n2 or n2 in n1):
                    severity = "red"
                    reason = f"主体金属材质冲突：源库「{v1}」对查证「{v2}」"

        diffs.append({
            "attr": code,
            "label": label_map.get(code, code),
            "severity": severity,
            "stage1": v1,
            "stage2": v2,
            "reason": reason,
        })

    # Sort red before yellow
    diffs.sort(key=lambda d: (0 if d["severity"] == "red" else 1, d["attr"]))
    return diffs


# ---------------------------------------------------------------------------
# Stage 1: Pure-Text Extraction (WeMM-Ecom-35B-A3B-FP8)
# ---------------------------------------------------------------------------


def build_stage1_system_prompt() -> str:
    return f"""你是顶级奢侈品与二手商品结构化属性提取专家。当前为流水线【第一步：纯文本高速清洗】，你只看商品标题与源表字段，不看图片。

请严格遵守以下规则：
1. 判断商品所属主品类（仅从：腕表、鞋靴、箱包、首饰/饰品、服装、非主品类 中选一个）。独立替换表带、独立链绳、独立钥匙扣、空盒、赠品归为「非主品类」。
2. 仅提取文本中明确提到的属性值，严禁凭品牌猜测产地、年份、机芯或未写出的参数！
3. **货号提取铁律**：完整保留商品完整型号/货号，**严禁在空格处截断多段奢品货号**（例如爱马仕 H211954Z H90、香奈儿 G02819 B13973 94305 必须完整保留在 model_code 中）！若只有「编码款」「无货号」等占位词则 model_code 留空。
4. 严格按目标品类的英文字段 code 输出 attributes：
{ALL_SCHEMAS_COMPACT}

严格返回合法纯 JSON（无 markdown 围栏；JSON 字符串值内严禁出现未转义英文双引号 `"`，如需引用请一律用中文书名号「」或单引号）：
{{
  "category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "attributes": {{
    "<exact_attr_code>": "文本中明确提取的值"
  }}
}}"""


async def run_stage1_text_batch(
    samples: list[dict[str, Any]],
    *,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "tencent/WeMM-Ecom-35B-A3B-FP8",
    concurrency: int = 16,
) -> list[dict[str, Any]]:
    sys_prompt = build_stage1_system_prompt()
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
                lines.append(f"{k}: {sv[:300]}")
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
                    "max_tokens": 1200,
                    "response_format": {"type": "json_object"},
                    "chat_template_kwargs": {"enable_thinking": False},
                }
                resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=90.0)
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = _parse_json_lenient(content)
                raw_cat = str(parsed.get("category") or it.get("expectedCategory") or "非主品类").strip()
                cat_alias = {
                    "腕表": "腕表", "手表": "腕表", "鞋靴": "鞋靴", "鞋履": "鞋靴",
                    "箱包": "箱包", "首饰": "首饰/饰品", "珠宝": "首饰/饰品", "首饰/饰品": "首饰/饰品",
                    "服装": "服装", "服饰": "服装", "非主品类": "非主品类",
                }
                cat = cat_alias.get(raw_cat, raw_cat)
                if cat not in SINGLE_PASS_CATEGORY_SCHEMA and cat != "非主品类":
                    cat = str(it.get("expectedCategory") or "非主品类")

                schema = SINGLE_PASS_CATEGORY_SCHEMA.get(cat, [])
                # Always preserve brand & model_code even if Stage 1 tags 非主品类 so Stage 2 can rescue misclassifications
                allowed = {c for c, _ in schema} | {"brand", "model_code"}
                label_to_code = {lbl: c for c, lbl in schema}
                label_to_code.setdefault("品牌", "brand")
                label_to_code.setdefault("型号", "model_code")
                label_to_code.setdefault("货号", "model_code")
                clean_attrs: dict[str, str] = {}
                for k, v in (parsed.get("attributes") or {}).items():
                    rk = str(k).strip()
                    code = rk if rk in allowed else label_to_code.get(rk) or KEY_ALIASES.get(rk, "")
                    if not code or code not in allowed:
                        continue
                    val = "、".join(str(x).strip() for x in v if str(x).strip()) if isinstance(v, list) else str(v or "").strip()
                    if not val or val.lower() in PLACEHOLDER_NOISE:
                        continue
                    clean_attrs[code] = val

                # Recover full multi-token model_code / brand if raw bound field explicitly has a clean ASCII model/brand field
                for mk in ("model", "model_no", "model_code", "sku_code", "sku_name", "style_code", "item_no", "product_code", "货号", "型号"):
                    bv = str(bound.get(mk) or "").strip()
                    if bv and re.fullmatch(r"[A-Za-z0-9._/\- ]+", bv) and is_valid_model_code(bv):
                        cur_mc = clean_attrs.get("model_code", "")
                        if not cur_mc or (len(bv) > len(cur_mc) and bv.upper().startswith(cur_mc.upper())):
                            clean_attrs["model_code"] = bv
                            break
                if not clean_attrs.get("brand"):
                    for bk in ("brand_name", "brand", "brand_name_en", "brand_name_cn"):
                        bv = str(bound.get(bk) or "").strip()
                        if bv and bv.lower() not in PLACEHOLDER_NOISE:
                            clean_attrs["brand"] = bv
                            break

                brand = clean_attrs.get("brand", "")
                mc = clean_attrs.get("model_code", "")
                valid_mc = is_valid_model_code(mc)
                if not valid_mc and mc:
                    clean_attrs.pop("model_code", None)
                    mc = ""
                sq = build_pure_search_query(brand, mc) if (brand and valid_mc) else ""
                ck = normalize_cache_key(brand, mc) if (brand and valid_mc) else ""

                return {
                    **it,
                    "status": "ok",
                    "category": cat,
                    "attributes": clean_attrs,
                    "hasValidModelCode": valid_mc,
                    "search_query": sq,
                    "cacheKey": ck,
                    "latencySec": round(time.perf_counter() - t0, 2),
                }
            except Exception as exc:
                return {
                    **it,
                    "status": "error",
                    "error": str(exc),
                    "category": str(it.get("expectedCategory") or "非主品类"),
                    "attributes": {},
                    "hasValidModelCode": False,
                    "search_query": "",
                    "cacheKey": "",
                    "latencySec": round(time.perf_counter() - t0, 2),
                }

    async with httpx.AsyncClient(trust_env=False) as client:
        return list(await asyncio.gather(*[_one(client, it) for it in samples]))


# ---------------------------------------------------------------------------
# Stage 2: Blind Code Search + Model Cache + 3-Layer Ref Image Selection
# ---------------------------------------------------------------------------


def build_stage2_blind_prompt(s1_item: dict[str, Any]) -> str:
    """100% blind to Stage 1's color/series/material/size to eliminate anchoring bias."""
    cat = s1_item.get("category") or ""
    sq = s1_item.get("search_query") or ""
    orig_model = str((s1_item.get("attributes") or {}).get("model_code") or "").strip()

    if cat in SINGLE_PASS_CATEGORY_SCHEMA:
        target_hint = f"参考字段表【{cat}】（若权威网页证实实际为其他品类或非主品类，请切换 category 并用对应字段表）：" + "、".join(
            f"{lbl}({code})" for code, lbl in SINGLE_PASS_CATEGORY_SCHEMA[cat]
        )
    else:
        target_hint = "请根据权威网页确定真实品类并使用对应字段表。"

    return f"""你是极其严谨的奢侈品 SKU 建库核验专家。当前为流水线【第二步 v3：纯货号盲搜核验 + 多源参考主图精选】。

待核验货号（盲搜模式，不提供上游脏描述，完全以权威网页实证为准）：
- 去偏搜索词：{sq}
- 原始输入货号（严禁擅自改写）：{orig_model}

【强制红线】你必须先调用 web_search 工具检索去偏搜索词，再基于工具返回的真实结果输出 JSON；绝不允许在未调用任何工具的情况下直接凭记忆作答！

【检索策略与预算（最多 3 次 web_search + 最多 4 次 web_fetch，总计不超过 7 次）】
1. 第一搜直接搜去偏搜索词「{sq}」。
2. 若完整货号无原页，第二搜强制拆段排雷（分别搜「品牌 + 基础款号」与「品牌 + 材质/色号段」）。
3. 严禁把 Keenable 价格聚合卡片（cards.keenable.ai）单独当作证据源，必须抓取品牌官网或真实商家/专业参数库原页！
4. 抓完最相关的 2–4 个权威页面后立刻输出最终 JSON，绝不超过 7 次工具调用。

【A/B/C/D 四级证据分级】
- **A（官网完整号）**：品牌官网、官网历史快照或官方 PDF 明确匹配完整目标货号且读到正文参数（允许合理官方前缀与分隔符规范化，如卡地亚 N8515192 == CRN8515192、劳力士 m178158-0087 == 178158-0087、连字符与下划线互换）。官网 404 无正文不给 A。
- **B（权威第三方完整号）**：至少 1 家权威授权经销商/主流奢品平台或独立参数页（StockX、GOAT、FARFETCH、REVERSIBLE、SASOM、Novelship、Kream、腕表之家独立参数页、Prestige Time、Luxury Bazaar、Sotheby's、Christie's、Giglio、TheBS 等）有完整目标货号的独立商品原页且核心参数明确；或至少 2 家专业表库共同完整匹配。
- **C（部分/同款推导）**：基础款号匹配但颜色/材质/尺码尾缀未证实；或输入为短基础号导致一码多色（此时**颜色槽必须留空**，只填基础款共享结构属性！）；或仅存侧栏标题/残缺摘要。
- **D（未识别）**：完整货号及基础款号本身均无可靠商品原页匹配（或只有 cards.keenable.ai 聚合卡/不同基础款号）。
  - **D 级铁律**：`attributes` 必须严格留空 `{{}}`！`reference_images` 留空 `[]`！`category` 保持「{cat}」！

【七条防污染与槽位精度硬规则】
1. 绝不跨相邻基础款号借用属性。
2. **严禁按品牌总部国家默认填产地**：`origin`（产地）只有在抓取原页正文明确写出 Made in XX / 产地 XX 时才填，未写必须留空！
3. **严禁按织法脑补纤维成分**：未见明确成分表时 `fiber_composition` 留空；只写 crepe de chine 未标纤维时只写「双绉」，绝不擅自加「真丝」！
4. **严禁跨款色码推导混作实证**：仅在同品牌其他款式上查到的色码只记入 `verification_note`，绝不作为确证值写入 `color`；短基础号一码多色时 `color` 留空！
5. 绝不擅自改写用户货号后缀（`attributes.model_code` 保留 `{orig_model}`）。
6. 独立替换表带、独立替换链绳、独立钥匙扣/包挂件必须将 `category` 标为 `非主品类`。
7. `strap_drop_cm` 只填肩带垂直垂距（20–65cm），不填总长；钻石色级 `gemstone_color_grade` 与净度 `gemstone_clarity` 严格分槽。

【参考主图精选（reference_images，供第三步双图并排核验）】
- 仅在 `evidence_grade` 为 A/B（或明确匹配该具体变体的 C 级原页）时，从 `web_fetch` 抓回的正文 Markdown 中挑选 **1–3 张高清目标商品主图 URL**！
- URL 必须**逐字原样复制**自工具返回正文，绝不编造；优先从 2 个不同网站各挑 1 张主图；严禁挑选 `.svg`、Logo、国旗、图标、横幅广告、以及「You May Also Like / 猜你喜欢」推荐位他款图片！一码多色的短号或 D 级输出 `[]`。

【目标字段（attributes 的 key 严格使用括号内英文 code）】
{target_hint}
（全品类字段表：
{ALL_SCHEMAS_COMPACT}）

最终回复必须只包含一个纯 JSON 对象：
{{
  "category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "evidence_grade": "A|B|C|D",
  "verification_note": "简明说明匹配依据、来源分歧及未公开项",
  "attributes": {{
    "<exact_attr_code>": "规范中文值"
  }},
  "sources": [
    {{"title": "来源站名", "url": "https://..."}}
  ],
  "reference_images": [
    {{"url": "逐字复制自web_fetch正文的高清商品主图URL", "page_url": "所属来源页URL", "alt": "原图alt"}}
  ]
}}"""


def extract_json_from_stdout(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S | re.I)
    for block in reversed(fenced):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict) and ("evidence_grade" in obj or "attributes" in obj):
                return obj
        except Exception:
            continue
    decoder = json.JSONDecoder()
    cands = []
    idx = 0
    while idx < len(text):
        pos = text.find("{", idx)
        if pos < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
            if isinstance(obj, dict) and ("evidence_grade" in obj or "attributes" in obj):
                cands.append(obj)
            idx = max(pos + 1, end)
        except Exception:
            idx = pos + 1
    if cands:
        return cands[-1]
    try:
        return _parse_json_lenient(text)
    except Exception:
        return None


def read_session_tool_urls(session_root: Path) -> tuple[int, set[str], list[tuple[str, str, str]]]:
    tool_result_count = 0
    exact_urls: set[str] = set()
    md_imgs: list[tuple[str, str, str]] = []
    if not session_root.exists():
        return tool_result_count, exact_urls, md_imgs

    url_re = re.compile(r"https?://[^\s\)\"'\<\>\\]+")
    for p in sorted(session_root.rglob("*.zstd")):
        proc = subprocess.run(["zstd", "-dc", str(p)], capture_output=True, text=True, errors="ignore")
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            if '"tool/result"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") != "tool/result":
                continue
            tool_result_count += 1
            raw = json.dumps(obj, ensure_ascii=False)
            texts: list[str] = []

            def _collect(x: Any) -> None:
                if isinstance(x, str):
                    texts.append(x)
                elif isinstance(x, dict):
                    for v in x.values():
                        _collect(v)
                elif isinstance(x, list):
                    for v in x:
                        _collect(v)

            _collect(obj)
            joined = "\n".join(texts)
            page_url = ""
            for t in texts:
                if t.startswith("http") and len(t) < 300 and "\n" not in t:
                    page_url = t
                    break
            for u in url_re.findall(joined):
                exact_urls.add(u.rstrip(".,;:"))
            for alt, u in MD_IMG_RE.findall(joined):
                u_clean = u.rstrip(".,;:")
                exact_urls.add(u_clean)
                md_imgs.append((u_clean, alt.strip(), page_url))
            for u in ANY_IMG_RE.findall(raw):
                exact_urls.add(u.rstrip(".,;:"))
    return tool_result_count, exact_urls, md_imgs


def pick_fallback_images(
    md_imgs: list[tuple[str, str, str]],
    s1_item: dict[str, Any],
    sources: list[dict[str, str]],
) -> list[dict[str, str]]:
    brand = str((s1_item.get("attributes") or {}).get("brand") or "").lower()
    brand_tokens = [t for t in re.split(r"[/\s\-&]+", brand) if len(t) >= 3]
    model = str((s1_item.get("attributes") or {}).get("model_code") or "").lower()
    model_core = re.sub(r"[^a-z0-9]", "", model)
    source_domains = {get_domain(s.get("url", "")) for s in sources if s.get("url")}

    scored: list[tuple[int, str, str, str]] = []
    seen: set[str] = set()
    for u, alt, page_url in md_imgs:
        if u in seen or is_junk_image_url(u) or is_banned_aggregator(u):
            continue
        seen.add(u)
        score = 0
        low_alt = alt.lower()
        low_u = u.lower()
        if model_core and len(model_core) >= 5 and (
            model_core in re.sub(r"[^a-z0-9]", "", low_u)
            or model_core in re.sub(r"[^a-z0-9]", "", low_alt)
        ):
            score += 5
        if any(bt in low_alt for bt in brand_tokens):
            score += 3
        if any(bt in low_u for bt in brand_tokens):
            score += 2
        if "hero" in low_u or "product" in low_u:
            score += 1
        if page_url and get_domain(page_url) in source_domains:
            score += 1
        if score >= 3:
            scored.append((score, u, alt, page_url))

    scored.sort(key=lambda x: x[0], reverse=True)
    out: list[dict[str, str]] = []
    used_domains: set[str] = set()
    for _, u, alt, page_url in scored:
        dom = get_domain(page_url or u)
        if len(out) >= 3:
            break
        if dom in used_domains and len(out) >= 1:
            continue
        used_domains.add(dom)
        out.append({"url": u, "page_url": page_url, "alt": alt[:120], "pickedBy": "fallback"})
    return out


def sanitize_stage2_v3(
    parsed: dict[str, Any],
    s1_item: dict[str, Any],
    session_root: Path,
) -> dict[str, Any]:
    grade = str(parsed.get("evidence_grade") or "").strip().upper()
    if grade not in ("A", "B", "C", "D"):
        grade = "D" if not parsed.get("attributes") else "C"

    orig_cat = s1_item.get("category") or "非主品类"
    raw_cat = str(parsed.get("category") or orig_cat).strip()
    cat_alias = {
        "腕表": "腕表", "手表": "腕表", "鞋靴": "鞋靴", "鞋履": "鞋靴",
        "箱包": "箱包", "首饰": "首饰/饰品", "珠宝": "首饰/饰品", "首饰/饰品": "首饰/饰品",
        "服装": "服装", "服饰": "服装", "非主品类": "非主品类",
    }
    cat = cat_alias.get(raw_cat, raw_cat)
    if cat not in SINGLE_PASS_CATEGORY_SCHEMA and cat != "非主品类":
        cat = orig_cat

    raw_sources = parsed.get("sources") or []
    sources: list[dict[str, str]] = []
    dropped_agg = 0
    for s in raw_sources:
        u = str(s.get("url") if isinstance(s, dict) else s or "").strip()
        if not u.startswith("http"):
            continue
        if is_banned_aggregator(u):
            dropped_agg += 1
            continue
        t = str(s.get("title") or "").strip() if isinstance(s, dict) else get_domain(u)
        sources.append({"title": t or get_domain(u), "url": u})

    # Hard anti-aggregator guardrail: if ONLY cards.keenable.ai was cited, force Grade D!
    if dropped_agg > 0 and not sources and grade != "D":
        grade = "D"

    tool_result_count, exact_tool_urls, md_imgs = read_session_tool_urls(session_root)

    if grade == "D":
        return {
            "category": orig_cat,
            "evidence_grade": "D",
            "verification_level": "not_found",
            "verification_note": str(parsed.get("verification_note") or "").strip(),
            "attributes": {},
            "sources": sources,
            "tool_result_count": tool_result_count,
            "ref_image_audit": {
                "model_raw_count": len(parsed.get("reference_images") or []),
                "rejected_unverified": 0,
                "rejected_junk": 0,
                "candidates": [],
                "reason": "grade_D_blocked",
            },
        }

    schema = SINGLE_PASS_CATEGORY_SCHEMA.get(cat, [])
    allowed = {c for c, _ in schema}
    label_to_code = {lbl: c for c, lbl in schema}
    raw_attrs = parsed.get("attributes") if isinstance(parsed.get("attributes"), dict) else {}

    clean_attrs: dict[str, str] = {}
    orig_model = str((s1_item.get("attributes") or {}).get("model_code") or "").strip()
    for k, v in raw_attrs.items():
        rk = str(k).strip()
        code = rk if rk in allowed else label_to_code.get(rk) or KEY_ALIASES.get(rk, "")
        if not code or code not in allowed or code in SKU_LEVEL_LOCKED_CODES:
            continue
        if isinstance(v, list):
            v = "、".join(str(x).strip() for x in v if str(x).strip())
        elif isinstance(v, dict):
            v = v.get("v") or v.get("value") or ""
        val = str(v if v is not None else "").strip()
        if not val or val.lower() in PLACEHOLDER_NOISE:
            continue
        if any(val.startswith(p) for p in ("未公开", "未确认", "暂不确认", "暂无", "未知")):
            continue
        if code == "strap_drop_cm":
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", val)]
            if nums and max(nums) > 85.0:
                continue
        clean_attrs[code] = val

    cg = clean_attrs.get("gemstone_color_grade", "")
    m_gvs = re.fullmatch(r"([D-Z](?:-[D-Z])?)\s*(IF|VVS1|VVS2|VVS|VS1|VS2|VS|SI1|SI2|SI)", cg, flags=re.I)
    if m_gvs:
        clean_attrs["gemstone_color_grade"] = m_gvs.group(1).upper()
        if "gemstone_clarity" not in clean_attrs:
            clean_attrs["gemstone_clarity"] = m_gvs.group(2).upper()

    if orig_model and "model_code" in clean_attrs:
        mc = clean_attrs["model_code"]
        norm_o = re.sub(r"[^A-Za-z0-9]", "", orig_model).upper()
        norm_n = re.sub(r"[^A-Za-z0-9]", "", mc).upper()
        if norm_n != norm_o and norm_n.startswith(norm_o):
            clean_attrs["model_code"] = orig_model
            if grade in ("A", "B"):
                grade = "C"

    raw_refs = parsed.get("reference_images") or []
    verified_cands: list[dict[str, str]] = []
    rejected_unverified = 0
    rejected_junk = 0
    seen_u: set[str] = set()
    for r in raw_refs:
        u = str(r.get("url") if isinstance(r, dict) else r or "").strip().rstrip(".,;:")
        if not u or u in seen_u:
            continue
        seen_u.add(u)
        if u not in exact_tool_urls and u.replace("&", "&amp;") not in exact_tool_urls:
            rejected_unverified += 1
            continue
        if is_junk_image_url(u) or is_banned_aggregator(u):
            rejected_junk += 1
            continue
        verified_cands.append({
            "url": u,
            "page_url": str(r.get("page_url") or "").strip() if isinstance(r, dict) else "",
            "alt": str(r.get("alt") or "").strip()[:120] if isinstance(r, dict) else "",
            "pickedBy": "model",
        })

    if not verified_cands and grade in ("A", "B"):
        verified_cands = pick_fallback_images(md_imgs, s1_item, sources)

    ver_compat = "exact_sku_verified" if grade in ("A", "B") else "cross_inferred"
    return {
        "category": cat,
        "evidence_grade": grade,
        "verification_level": ver_compat,
        "verification_note": str(parsed.get("verification_note") or "").strip(),
        "attributes": clean_attrs,
        "sources": sources,
        "tool_result_count": tool_result_count,
        "ref_image_audit": {
            "model_raw_count": len(raw_refs),
            "rejected_unverified": rejected_unverified,
            "rejected_junk": rejected_junk,
            "candidates": verified_cands,
        },
    }


async def validate_and_cache_ref_images(
    client: httpx.AsyncClient,
    candidates: list[dict[str, str]],
    cache_dir: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not candidates:
        return [], []
    cache_dir.mkdir(parents=True, exist_ok=True)
    passed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    for cand in candidates[:5]:
        url = cand["url"]
        dl_url = normalize_download_url(url)
        page_url = cand.get("page_url") or ""
        dom = get_domain(page_url or dl_url)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        if page_url.startswith("http"):
            headers["Referer"] = page_url
        try:
            resp = await client.get(dl_url, headers=headers, follow_redirects=True, timeout=25.0)
            if resp.status_code != 200:
                failed.append({"url": url, "reason": f"http_{resp.status_code}"})
                continue
            ct = (resp.headers.get("content-type") or "").lower()
            if "svg" in ct or "html" in ct or "text/" in ct:
                failed.append({"url": url, "reason": f"bad_content_type:{ct[:40]}"})
                continue
            raw_bytes = resp.content
            if len(raw_bytes) < 2500:
                failed.append({"url": url, "reason": f"too_small_bytes:{len(raw_bytes)}"})
                continue
            img = Image.open(io.BytesIO(raw_bytes))
            img.load()
            w, h = img.size
            if min(w, h) < 160 or max(w, h) < 240:
                failed.append({"url": url, "reason": f"too_small_dim:{w}x{h}"})
                continue
            ratio = w / max(1, h)
            if ratio < 0.28 or ratio > 4.2:
                failed.append({"url": url, "reason": f"bad_aspect:{ratio:.2f}"})
                continue
            rgb = img.convert("RGB")
            stat = ImageStat.Stat(rgb.resize((64, 64)))
            if max(stat.stddev) < 4.0:
                failed.append({"url": url, "reason": "blank_image"})
                continue
            fp = hashlib.sha256(rgb.resize((16, 16)).tobytes()).hexdigest()[:16]
            if fp in seen_hashes:
                failed.append({"url": url, "reason": "duplicate_visual"})
                continue
            seen_hashes.add(fp)
            thumb = rgb.copy()
            thumb.thumbnail((768, 768), Image.Resampling.LANCZOS)
            url_hash = hashlib.sha256(dl_url.encode("utf-8")).hexdigest()[:16]
            fname = f"ref_{url_hash}.jpg"
            out_file = cache_dir / fname
            thumb.save(out_file, format="JPEG", quality=88)
            passed.append({
                "url": url,
                "page_url": page_url,
                "domain": dom,
                "alt": cand.get("alt") or "",
                "pickedBy": cand.get("pickedBy") or "model",
                "origDim": f"{w}x{h}",
                "area": w * h,
                "filename": fname,
                "localPath": str(out_file),
            })
        except Exception as exc:
            failed.append({"url": url, "reason": f"exc:{str(exc)[:60]}"})

    if not passed:
        return [], failed
    by_dom: dict[str, list[dict[str, Any]]] = {}
    for p in passed:
        by_dom.setdefault(p["domain"] or "unknown", []).append(p)
    for dom_list in by_dom.values():
        dom_list.sort(key=lambda x: x["area"], reverse=True)
    doms_ordered = sorted(by_dom.keys(), key=lambda d: by_dom[d][0]["area"], reverse=True)
    selected = [by_dom[d][0] for d in doms_ordered[:2]]
    return selected, failed


async def run_stage2_search_batch(
    s1_items: list[dict[str, Any]],
    *,
    ref_cache_dir: Path,
    keenable_api_key: str,
    dsh_bin: str = "dsh",
    dsh_profile: str = "ecom-search",
    dsh_base_patch: Path = Path("/home/ubuntu/.dsh/profiles/ecom-search/override.patch.yml"),
    session_base: Path = Path("/tmp/dsh-ecom-v3-prod-sessions"),
    model_cache_store: Any = None,
    concurrency: int = 10,
    progress_cb: Any = None,
) -> list[dict[str, Any]]:
    base_patch_text = dsh_base_patch.read_text(encoding="utf-8")
    sem = asyncio.Semaphore(concurrency)
    in_flight_by_key: dict[str, asyncio.Future[dict[str, Any]]] = {}
    key_lock = asyncio.Lock()

    async def _search_uncached(http_client: httpx.AsyncClient, s1_it: dict[str, Any]) -> dict[str, Any]:
        prompt = build_stage2_blind_prompt(s1_it)
        env = dict(os.environ)
        env["KEENABLE_API_KEY"] = keenable_api_key
        env["LOCAL_LLM_API_KEY"] = "EMPTY"

        uid = re.sub(r"[^A-Za-z0-9_-]", "", str(s1_it.get("recordId") or s1_it.get("idx") or "x"))[:24]
        session_root = session_base / f"s_{uid}"

        t0 = time.perf_counter()
        async with sem:
            for attempt in range(3):
                try:
                    if session_root.exists():
                        shutil.rmtree(session_root, ignore_errors=True)
                    session_root.mkdir(parents=True, exist_ok=True)
                    patch_file = session_root / "override.patch.yml"
                    patch_file.write_text(
                        base_patch_text.replace("root: /tmp/dsh-ecom-search-sessions", f"root: {session_root}"),
                        encoding="utf-8",
                    )
                    cmd = [dsh_bin, "--profile", dsh_profile, "--patch", str(patch_file), "-"]
                    cur_prompt = (
                        prompt
                        if attempt == 0
                        else (
                            "【严重警告】你上一轮没有调用 web_search 工具就凭记忆作答，违反红线！现在立刻调用 web_search 检索下方商品，严禁跳过工具！\n\n"
                            + prompt
                        )
                    )
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                    )
                    try:
                        stdout_b, _ = await asyncio.wait_for(
                            proc.communicate(input=cur_prompt.encode("utf-8")),
                            timeout=240.0,
                        )
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
                        raise TimeoutError("dsh timed out")
                    stdout = stdout_b.decode("utf-8", errors="replace")
                    parsed = extract_json_from_stdout(stdout)
                    if parsed is not None:
                        cleaned = sanitize_stage2_v3(parsed, s1_it, session_root)
                        if cleaned.get("tool_result_count", 0) == 0 and attempt < 2:
                            continue
                        cands = cleaned["ref_image_audit"]["candidates"]
                        validated, dl_failed = await validate_and_cache_ref_images(http_client, cands, ref_cache_dir)
                        cleaned["ref_image_audit"]["validated"] = validated
                        cleaned["ref_image_audit"]["download_failed"] = dl_failed
                        cleaned["validated_ref_images"] = validated
                        res = {
                            "status": "ok",
                            "cacheHit": False,
                            "attempts": attempt + 1,
                            "latencySec": round(time.perf_counter() - t0, 2),
                            **cleaned,
                        }
                        # Persist A/B verified results into model search cache
                        ck = s1_it.get("cacheKey") or ""
                        if model_cache_store is not None and ck and cleaned["evidence_grade"] in ("A", "B"):
                            try:
                                model_cache_store.upsert_model_search_cache(
                                    cache_key=ck,
                                    norm_brand=normalize_brand_for_cache(str((s1_it.get("attributes") or {}).get("brand") or "")),
                                    norm_model=re.sub(r"[^A-Za-z0-9]", "", str((s1_it.get("attributes") or {}).get("model_code") or "")).upper(),
                                    category=cleaned["category"],
                                    evidence_grade=cleaned["evidence_grade"],
                                    verification_note=cleaned["verification_note"],
                                    attributes=cleaned["attributes"],
                                    sources=cleaned["sources"],
                                    ref_images=validated,
                                    tool_result_count=cleaned.get("tool_result_count", 1),
                                )
                            except Exception:
                                pass
                        return res
                    if attempt == 2:
                        return {
                            "status": "parse_error",
                            "cacheHit": False,
                            "category": s1_it.get("category") or "非主品类",
                            "evidence_grade": "D",
                            "verification_note": "搜索输出 JSON 解析失败",
                            "attributes": {},
                            "sources": [],
                            "validated_ref_images": [],
                            "latencySec": round(time.perf_counter() - t0, 2),
                        }
                except Exception as exc:
                    if attempt == 2:
                        return {
                            "status": "error",
                            "cacheHit": False,
                            "error": str(exc),
                            "category": s1_it.get("category") or "非主品类",
                            "evidence_grade": "D",
                            "verification_note": f"联网核验异常：{exc}",
                            "attributes": {},
                            "sources": [],
                            "validated_ref_images": [],
                            "latencySec": round(time.perf_counter() - t0, 2),
                        }
        raise RuntimeError("unreachable")

    async def _run_one(http_client: httpx.AsyncClient, s1_it: dict[str, Any]) -> dict[str, Any]:
        if not s1_it.get("hasValidModelCode") or not s1_it.get("search_query"):
            out = {
                "idx": s1_it.get("idx"),
                "recordId": s1_it.get("recordId"),
                "search_query": "",
                "status": "skipped_no_model",
                "cacheHit": False,
                "category": s1_it.get("category") or "非主品类",
                "evidence_grade": "D",
                "verification_note": "无有效型号或为噪声占位码，跳过联网搜索",
                "attributes": {},
                "sources": [],
                "validated_ref_images": [],
                "s1_s2_diffs": [],
                "latencySec": 0.0,
            }
            if progress_cb:
                progress_cb(out)
            return out

        ck = s1_it.get("cacheKey") or ""
        cached = None
        if model_cache_store is not None and ck:
            cached = model_cache_store.get_model_search_cache(ck)
        if cached is not None:
            s2_base = {
                "status": "ok",
                "cacheHit": True,
                "category": cached["category"],
                "evidence_grade": cached["evidenceGrade"],
                "verification_level": "exact_sku_verified" if cached["evidenceGrade"] in ("A", "B") else "cross_inferred",
                "verification_note": cached["verificationNote"],
                "attributes": cached["attributes"],
                "sources": cached["sources"],
                "validated_ref_images": cached["refImages"],
                "tool_result_count": cached.get("toolResultCount", 1),
                "latencySec": 0.0,
            }
        else:
            # In-batch dedup so duplicate models inside the same batch only search ONCE!
            fut: asyncio.Future[dict[str, Any]] | None = None
            is_owner = False
            async with key_lock:
                if ck and ck in in_flight_by_key:
                    fut = in_flight_by_key[ck]
                elif ck:
                    fut = asyncio.get_running_loop().create_future()
                    in_flight_by_key[ck] = fut
                    is_owner = True
            if fut is not None and not is_owner:
                s2_base = dict(await fut)
                s2_base["cacheHit"] = True
            else:
                try:
                    s2_base = await _search_uncached(http_client, s1_it)
                    if fut is not None and not fut.done():
                        fut.set_result(s2_base)
                except Exception as exc:
                    if fut is not None and not fut.done():
                        fut.set_exception(exc)
                    raise

        diffs = compute_s1_s2_diffs(
            s1_it.get("category") or "",
            s1_it.get("attributes") or {},
            s2_base.get("category") or "",
            s2_base.get("attributes") or {},
            s2_base.get("evidence_grade") or "D",
        )
        out = {
            "idx": s1_it.get("idx"),
            "recordId": s1_it.get("recordId"),
            "search_query": s1_it.get("search_query") or "",
            **s2_base,
            "s1_s2_diffs": diffs,
        }
        if progress_cb:
            progress_cb(out)
        return out

    async with httpx.AsyncClient(trust_env=False) as http_client:
        return list(await asyncio.gather(*[_run_one(http_client, it) for it in s1_items]))


# ---------------------------------------------------------------------------
# Stage 3: Mandatory Dual-Image Vision Audit & True-Conflict Adjudication
# ---------------------------------------------------------------------------


def _load_ref_jpg_data_url(rf: Mapping[str, Any], ref_cache_dir: Path) -> str | None:
    lp = rf.get("localPath")
    p = Path(lp) if lp else (ref_cache_dir / str(rf.get("filename") or ""))
    if not p.exists() or not p.is_file():
        return None
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def build_stage3_v3_system_prompt(cat: str, has_refs: bool, is_grade_d: bool) -> str:
    cols = "、".join(f"{lbl}({code})" for code, lbl in SINGLE_PASS_CATEGORY_SCHEMA.get(cat, ()))
    watch_rule = (
        "\n   - **腕表表带口径**：二手皮带表经常更换异色皮表带。只要表头（表壳形状/材质/颜色、表盘颜色/时标/指针、表圈）与参考图一致，即使皮表带颜色不同（如棕带对黑带）也判 `match`，并按图1实拍如实记录当前表带颜色；只有钢链变皮带、金壳变钢壳、盘面变色等硬变种差异才判 `variant_mismatch`。"
        if cat == "腕表"
        else ""
    )

    if has_refs:
        compare_block = f"""
1. **双图并排三角印证（图1 我方商品实拍图 vs 图2/图3 第二步来源参考官图）**：
   - 先核验参考图自身是否与第二步文字描述吻合（`ref_image_quality`）：
     - `clean`：参考图清晰展示与第二步文字一致的目标商品；
     - `partial_noisy`：两张参考图一好一坏，仅以准确那张为准；
     - `unusable`：参考图抓偏（广告、品牌 Logo、推荐位他款、鉴定场景照），当场作废参考图并退回「图1 vs 文字」核验，绝不冤枉图1！
   - 当参考图可用时，并排对比 **图1** 与 **图2/图3** 的轮廓、颜色、五金色、盘面/表圈、材质纹理、花纹、标志装饰：
     - `match`：同款式同变种（允许光线/角度/轻微使用痕迹差异）；{watch_rule}
     - `wrong_photo`：参考图与文字一致，但图1明显是不同品类或完全不同款式——严禁错图覆盖正确货号属性！
     - `variant_mismatch`：同基础款但颜色、五金色、盘面、材质等明确不符（非光线差异）。
   - 用一句简短人话写进 `ref_comparison`。"""
    elif is_grade_d:
        compare_block = """
1. **D 级/无型号隔离看图（无参考官图）**：
   - 第二步未查到公开档案，**严格只对照第一步纯文本**核验图1：
     - 若仅颜色等纯外观与源库脏文本有出入，图1本身清晰合理 → 判 `match`，并在 `adjudications` 里以实拍图为准纠偏改色！
     - 仅当大品类或主体款型完全矛盾（如文本写女鞋、图是手表）才判 `wrong_photo`。
   - `ref_image_quality` 固定填 `none`，`ref_comparison` 留空。"""
    else:
        compare_block = f"""
1. **单图核验（图1 我方商品实拍图 vs 一二步文字，无参考官图）**：
   - 判断图1是否与确认的商品一致（`match` / `wrong_photo` / `variant_mismatch`）。{watch_rule}
   - `ref_image_quality` 固定填 `none`，`ref_comparison` 留空。"""

    return f"""你是资深奢侈品多模态质检与冲突裁决专家。当前为流水线【第三步 v3：双图三角印证 + 缺失补充 + 真冲突裁决】。
{compare_block}

2. **缺失外观属性看图补充（visual_supplements）**：
   - 仅当 `photo_match == "match"` 时，对前序缺失但图1肉眼清晰可见的外观属性做补充（key 严格从该品类字段中选：{cols}）。
   - 视觉诚实红线：贵金属纯度、真鳄鱼皮 vs 压花牛皮、机芯型号、表径/尺寸数字、防水深度、重量、纤维百分比、产地、年份、尺码，严禁看图脑补！

3. **真冲突裁决（adjudications）**：
   - **仅对传入的「待裁决冲突列表」以及图1与前序文本/网页分歧的真冲突输出裁决**；普通「第一步空、第二步补全」的无分歧字段不要写进 `adjudications`！
   - 肉眼可见外观冲突看图拍板；肉眼不可测硬参数（尺寸数字、表径、纤维比例、机芯）诚实说明肉眼无法测量，采信第二步权威网页值作为推荐值。

严格返回合法纯 JSON（无 markdown 围栏；JSON 字符串值内严禁出现未转义英文双引号 `"`，如需引用请一律用中文书名号「」或单引号）：
{{
  "visual_summary": "一句话客观描述图1主体",
  "ref_image_quality": "clean|partial_noisy|unusable|none",
  "ref_comparison": "一句话总结图1与来源参考官图的视觉比对结论（无参考图时留空）",
  "photo_match": "match|wrong_photo|variant_mismatch",
  "photo_match_reason": "简短人话依据",
  "final_category": "腕表|鞋靴|箱包|首饰/饰品|服装|非主品类",
  "visual_supplements": {{
    "<attr_code>": "规范中文值"
  }},
  "adjudications": [
    {{"attr": "<attr_code>", "stage1": "第一步值", "stage2": "第二步值", "image": "图1所见", "final": "推荐裁决值", "reason": "简短人话理由"}}
  ]
}}"""


async def run_stage3_vision_batch(
    s1_items: list[dict[str, Any]],
    s2_by_id: Mapping[str, dict[str, Any]],
    *,
    ref_cache_dir: Path,
    base_url: str = "http://127.0.0.1:18010/v1",
    model_name: str = "Qwen/Qwen4-35B-A3B-FP8",
    concurrency: int = 16,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(concurrency)

    async def _one(client: httpx.AsyncClient, s1: dict[str, Any]) -> dict[str, Any]:
        rid = str(s1.get("recordId") or "")
        s2 = s2_by_id.get(rid) or {}
        s2_ok = s2.get("status") == "ok"
        grade = str(s2.get("evidence_grade") or "D").upper() if s2_ok else "D"
        cat = s2.get("category") if s2_ok and (s2.get("category") in SINGLE_PASS_CATEGORY_SCHEMA or s2.get("category") == "非主品类") else (s1.get("category") or "非主品类")

        img_url = str(s1.get("imageUrl") or "").strip()
        if not img_url:
            return {
                "idx": s1.get("idx"),
                "recordId": rid,
                "triggered": False,
                "mode": "no_product_image",
                "status": "skipped",
                "photo_match": "no_image",
                "ref_image_quality": "none",
                "final_category": cat,
                "visual_supplements": {},
                "adjudications": [],
            }

        data_url, img_audit = await fetch_image_for_single_pass(client, img_url, max_edge=1024)
        if not data_url:
            return {
                "idx": s1.get("idx"),
                "recordId": rid,
                "triggered": True,
                "mode": "image_failed",
                "status": "image_failed",
                "photo_match": "image_failed",
                "ref_image_quality": "none",
                "imageAudit": img_audit,
                "final_category": cat,
                "visual_supplements": {},
                "adjudications": [],
            }

        ref_items: list[dict[str, Any]] = []
        if grade != "D":
            for rf in (s2.get("validated_ref_images") or [])[:2]:
                durl = _load_ref_jpg_data_url(rf, ref_cache_dir)
                if durl:
                    ref_items.append({**rf, "dataUrl": durl})

        has_refs = len(ref_items) > 0
        is_grade_d = grade == "D"
        mode = "dual_image_verify" if has_refs else ("grade_d_isolated_verify" if is_grade_d else "single_image_verify")

        content_parts: list[dict[str, Any]] = [
            {"type": "text", "text": "【图1：待核验商品实拍图（我方商品库）】"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]
        for i, rf in enumerate(ref_items, start=2):
            lbl = f"【图{i}：第二步来源参考官图（来源：{rf.get('domain') or '未知'}，分辨率：{rf.get('origDim') or '?'}）】"
            content_parts.append({"type": "text", "text": lbl})
            content_parts.append({"type": "image_url", "image_url": {"url": rf["dataUrl"]}})

        diffs = s2.get("s1_s2_diffs") or []
        if is_grade_d:
            user_text = (
                f"原始标题：{s1.get('rawTitle', '')}\n"
                f"第一步（纯文本）品类={s1.get('category')}，属性={json.dumps(s1.get('attributes') or {}, ensure_ascii=False)}\n"
                f"第二步：未查到可靠公开档案（D 级），仅对照第一步纯文本核验图1并补充肉眼可见外观属性。"
            )
        else:
            user_text = (
                f"搜索货号：{s1.get('search_query', '')}\n"
                f"第一步（纯文本）品类={s1.get('category')}，属性={json.dumps(s1.get('attributes') or {}, ensure_ascii=False)}\n"
                f"第二步（权威查证）等级={grade}，品类={s2.get('category')}，属性={json.dumps(s2.get('attributes') or {}, ensure_ascii=False)}\n"
                f"待裁决冲突列表（一二步差异）={json.dumps(diffs, ensure_ascii=False)}\n"
                f"第二步核验说明={s2.get('verification_note', '')}"
            )
        content_parts.append({"type": "text", "text": user_text})

        t0 = time.perf_counter()
        async with sem:
            try:
                parsed = None
                last_exc: Exception | None = None
                for attempt_temp in (0.0, 0.2):
                    body = {
                        "model": model_name,
                        "messages": [
                            {"role": "system", "content": build_stage3_v3_system_prompt(cat, has_refs, is_grade_d)},
                            {"role": "user", "content": content_parts},
                        ],
                        "temperature": attempt_temp,
                        "max_tokens": 2200,
                        "response_format": {"type": "json_object"},
                        "chat_template_kwargs": {"enable_thinking": False},
                    }
                    resp = await client.post(f"{base_url}/chat/completions", json=body, timeout=150.0)
                    resp.raise_for_status()
                    content = resp.json()["choices"][0]["message"]["content"]
                    try:
                        parsed = _parse_json_lenient(content)
                        break
                    except Exception as parse_exc:
                        last_exc = parse_exc
                        continue
                if parsed is None:
                    raise last_exc or ValueError("Stage 3 returned invalid JSON")
                fcat = str(parsed.get("final_category") or cat).strip()
                if fcat not in SINGLE_PASS_CATEGORY_SCHEMA and fcat != "非主品类":
                    fcat = cat
                allowed = {c for c, _ in SINGLE_PASS_CATEGORY_SCHEMA.get(fcat, ())}
                pm = str(parsed.get("photo_match") or "match").strip()
                raw_sup = parsed.get("visual_supplements") if isinstance(parsed.get("visual_supplements"), dict) else {}
                clean_sup: dict[str, str] = {}
                if pm == "match":
                    for k, v in raw_sup.items():
                        code = str(k).strip()
                        val = str(v or "").strip()
                        if not code or (allowed and code not in allowed) or code in BANNED_IMAGE_ONLY or code in SKU_LEVEL_LOCKED_CODES:
                            continue
                        if not val or val.lower() in PLACEHOLDER_NOISE:
                            continue
                        clean_sup[code] = val

                # Filter adjudications to genuine conflicts only
                raw_adjs = parsed.get("adjudications") if isinstance(parsed.get("adjudications"), list) else []
                diff_codes = {d["attr"] for d in diffs}
                clean_adjs: list[dict[str, str]] = []
                for a in raw_adjs:
                    if not isinstance(a, dict):
                        continue
                    ac = str(a.get("attr") or "").strip()
                    a1 = str(a.get("stage1") or "").strip()
                    a2 = str(a.get("stage2") or "").strip()
                    aimg = str(a.get("image") or "").strip()
                    afin = str(a.get("final") or "").strip()
                    arsn = str(a.get("reason") or "").strip()
                    if not ac or not afin:
                        continue
                    # Keep if in deterministic diff list OR genuine visual contradiction with non-empty S1/S2
                    if ac in diff_codes or (a1 and a2 and not _is_trivial_equivalent(ac, a1, a2)) or (is_grade_d and a1 and aimg and not _is_trivial_equivalent(ac, a1, afin)):
                        clean_adjs.append({
                            "attr": ac,
                            "stage1": a1,
                            "stage2": a2,
                            "image": aimg,
                            "final": afin,
                            "reason": arsn,
                        })

                return {
                    "idx": s1.get("idx"),
                    "recordId": rid,
                    "triggered": True,
                    "mode": mode,
                    "refImageCount": len(ref_items),
                    "refDomains": [rf.get("domain") for rf in ref_items],
                    "status": "ok",
                    "latencySec": round(time.perf_counter() - t0, 2),
                    "imageAudit": img_audit,
                    "visual_summary": str(parsed.get("visual_summary") or "").strip(),
                    "ref_image_quality": str(parsed.get("ref_image_quality") or ("none" if not has_refs else "clean")).strip(),
                    "ref_comparison": str(parsed.get("ref_comparison") or "").strip(),
                    "photo_match": pm,
                    "photo_match_reason": str(parsed.get("photo_match_reason") or "").strip(),
                    "final_category": fcat,
                    "visual_supplements": clean_sup,
                    "adjudications": clean_adjs,
                }
            except Exception as exc:
                return {
                    "idx": s1.get("idx"),
                    "recordId": rid,
                    "triggered": True,
                    "mode": mode,
                    "refImageCount": len(ref_items),
                    "status": "error",
                    "error": str(exc),
                    "photo_match": "error",
                    "ref_image_quality": "none",
                    "final_category": cat,
                    "visual_supplements": {},
                    "adjudications": [],
                }

    async with httpx.AsyncClient(trust_env=False) as client:
        return list(await asyncio.gather(*[_one(client, it) for it in s1_items]))


# ---------------------------------------------------------------------------
# Stage 4: Strict Option-A 5-Gate Evaluation & Field-Level Audit Builder
# ---------------------------------------------------------------------------


def build_v3_audit_bundle(
    s1: Mapping[str, Any],
    s2: Mapping[str, Any],
    s3: Mapping[str, Any],
) -> dict[str, Any]:
    """Fuse Stage 1 + 2 + 3 under STRICT Option-A 5-Gate Policy (red & yellow both require review).

    5 Strict Auto-Approve Gates:
      1. codeVerified:    evidence_grade in (A, B) and finalCategory != 非主品类
      2. refImageValid:   dual_image_verify with ref_image_quality in (clean, partial_noisy)
      3. dualImageMatch:  dual-image comparison passed (photo_match == match with valid ref image)
      4. photoConsistent: photo_match == match (no wrong_photo / variant_mismatch / missing photo)
      5. noS1S2Conflict:  zero red AND zero yellow conflicts between Stage 1 and Stage 2
    """
    s1_cat = str(s1.get("category") or "非主品类")
    s1_attrs = dict(s1.get("attributes") or {})
    s2_grade = str(s2.get("evidence_grade") or "D").upper()
    s2_cat = str(s2.get("category") or s1_cat) if s2_grade != "D" else s1_cat
    s2_attrs = dict(s2.get("attributes") or {}) if s2_grade != "D" else {}
    s2_diffs = compute_s1_s2_diffs(s1_cat, s1_attrs, s2_cat, s2_attrs, s2_grade)

    pm = str(s3.get("photo_match") or "no_image")
    ref_qual = str(s3.get("ref_image_quality") or "none")
    mode = str(s3.get("mode") or "single_image_verify")
    s3_sup = dict(s3.get("visual_supplements") or {})
    s3_adjs = list(s3.get("adjudications") or [])
    adj_by_attr = {str(a.get("attr") or ""): a for a in s3_adjs if isinstance(a, Mapping) and a.get("attr")}

    final_cat = s2_cat if s2_cat == "非主品类" else str(s3.get("final_category") or s2_cat or s1_cat)
    schema = SINGLE_PASS_CATEGORY_SCHEMA.get(final_cat, [])
    diff_by_attr = {d["attr"]: d for d in s2_diffs}

    # Also detect D-grade visual override conflicts (where Stage 3 adjudicated a Stage 1 error visually)
    if s2_grade == "D":
        for ac, adj in adj_by_attr.items():
            if ac not in diff_by_attr and adj.get("stage1") and adj.get("final") and not _is_trivial_equivalent(ac, str(adj["stage1"]), str(adj["final"])):
                diff_by_attr[ac] = {
                    "attr": ac,
                    "label": SINGLE_PASS_ATTR_LABELS.get(ac, ac),
                    "severity": "yellow",
                    "stage1": str(adj["stage1"]),
                    "stage2": "",
                    "reason": str(adj.get("reason") or "实拍图与源库描述不一致"),
                }

    # Build fused attributes + per-field audit state (red / yellow / green / missing)
    pi_attributes: dict[str, dict[str, Any]] = {}
    audit_fields: list[dict[str, Any]] = []
    red_count = 0
    yellow_count = 0
    green_count = 0
    missing_count = 0

    # Category conflict card if category changed
    cat_diff = diff_by_attr.get("category")
    if cat_diff:
        red_count += 1
        audit_fields.append({
            "code": "category",
            "label": "品类",
            "auditState": "red",
            "statusTag": "未通过 · 品类冲突",
            "finalValue": final_cat,
            "recommendedValue": final_cat,
            "stage1Value": cat_diff["stage1"],
            "stage2Value": cat_diff["stage2"],
            "imageSeen": str(s3.get("visual_summary") or ""),
            "reason": cat_diff["reason"],
            "sourceBadge": "品类纠偏",
            "sourceStage": "adjudicated",
            "humanLocked": False,
        })

    for code, label in schema:
        if final_cat == "非主品类":
            break
        v1 = str(s1_attrs.get(code) or "").strip()
        v2 = str(s2_attrs.get(code) or "").strip()
        v3_sup = str(s3_sup.get(code) or "").strip()
        adj = adj_by_attr.get(code)
        diff = diff_by_attr.get(code)

        if code in SKU_LEVEL_LOCKED_CODES:
            # SKU-level fields strictly keep Stage 1 item value
            if v1:
                green_count += 1
                pi_attributes[code] = {"status": "ok", "value": v1, "rawValue": v1, "source": "text"}
                audit_fields.append({
                    "code": code,
                    "label": label,
                    "auditState": "green",
                    "statusTag": "单品原值",
                    "finalValue": v1,
                    "recommendedValue": v1,
                    "stage1Value": v1,
                    "stage2Value": "",
                    "imageSeen": "",
                    "reason": "",
                    "sourceBadge": "源文本",
                    "sourceStage": "stage1_text",
                    "humanLocked": False,
                })
            else:
                missing_count += 1
                audit_fields.append({
                    "code": code,
                    "label": label,
                    "auditState": "missing",
                    "statusTag": "未检出",
                    "finalValue": "",
                    "recommendedValue": "",
                    "stage1Value": "",
                    "stage2Value": "",
                    "imageSeen": "",
                    "reason": "",
                    "sourceBadge": "",
                    "sourceStage": "none",
                    "humanLocked": False,
                })
            continue

        if diff is not None:
            sev = diff["severity"]
            rec_val = str((adj or {}).get("final") or v2 or v1).strip()
            img_seen = str((adj or {}).get("image") or "").strip()
            rsn = str((adj or {}).get("reason") or diff.get("reason") or "").strip()
            if sev == "red":
                red_count += 1
                tag = "未通过 · 硬冲突" if code not in HARD_DIM_CODES else "未通过 · 疑似同款异规"
            else:
                yellow_count += 1
                tag = "有差异 · 建议纠偏"
            pi_attributes[code] = {
                "status": "ok",
                "value": rec_val,
                "rawValue": v1 or rec_val,
                "source": "conflict",
                "stage1Value": v1,
                "stage2Value": v2,
            }
            audit_fields.append({
                "code": code,
                "label": label,
                "auditState": sev,
                "statusTag": tag,
                "finalValue": rec_val,
                "recommendedValue": rec_val,
                "stage1Value": v1,
                "stage2Value": v2,
                "imageSeen": img_seen,
                "reason": rsn,
                "sourceBadge": "待裁决" if sev == "red" else "已纠偏",
                "sourceStage": "adjudicated",
                "humanLocked": False,
            })
            continue

        # No conflict -> pick fused value by priority
        final_val = ""
        src_key = "none"
        src_badge = ""
        src_stage = "none"
        if v2 and s2_grade in ("A", "B"):
            final_val = v2
            src_key = "text_and_image" if (pm == "match" and mode == "dual_image_verify" and ref_qual == "clean") else "text"
            if v1:
                src_badge = "一致" if not (mode == "dual_image_verify" and ref_qual == "clean") else "双图一致"
            else:
                src_badge = "官网实证" if s2_grade == "A" else "权威实证"
            src_stage = "stage2_verified"
        elif v3_sup and pm == "match":
            final_val = v3_sup
            src_key = "image"
            src_badge = "看图补全"
            src_stage = "stage3_vision"
        elif v2 and s2_grade == "C":
            final_val = v2
            src_key = "derived"
            src_badge = "同款推导"
            src_stage = "stage2_inferred"
        elif v1:
            final_val = v1
            src_key = "text"
            src_badge = "图文一致" if pm == "match" else "仅源文本"
            src_stage = "stage1_text"

        if final_val:
            green_count += 1
            pi_attributes[code] = {
                "status": "ok",
                "value": final_val,
                "rawValue": v1 or final_val,
                "source": src_key,
            }
            audit_fields.append({
                "code": code,
                "label": label,
                "auditState": "green",
                "statusTag": src_badge,
                "finalValue": final_val,
                "recommendedValue": final_val,
                "stage1Value": v1,
                "stage2Value": v2,
                "imageSeen": v3_sup if src_key == "image" else "",
                "reason": "",
                "sourceBadge": src_badge,
                "sourceStage": src_stage,
                "humanLocked": False,
            })
        else:
            missing_count += 1
            audit_fields.append({
                "code": code,
                "label": label,
                "auditState": "missing",
                "statusTag": "未检出",
                "finalValue": "",
                "recommendedValue": "",
                "stage1Value": "",
                "stage2Value": "",
                "imageSeen": "",
                "reason": "",
                "sourceBadge": "",
                "sourceStage": "none",
                "humanLocked": False,
            })

    # Evaluate STRICT Option-A 5 Gates
    gate_code_ab = s2_grade in ("A", "B") and final_cat != "非主品类" and len(s2_attrs) >= 2
    gate_ref_valid = mode == "dual_image_verify" and ref_qual in ("clean", "partial_noisy")
    gate_photo_match = pm == "match"
    gate_dual_match = gate_ref_valid and gate_photo_match
    gate_no_conflict = (red_count == 0 and yellow_count == 0)

    all_5_passed = gate_code_ab and gate_ref_valid and gate_photo_match and gate_dual_match and gate_no_conflict
    review_status = "auto_approved" if all_5_passed else "pending_review"

    if all_5_passed:
        review_priority = ""
    elif pm in ("wrong_photo", "variant_mismatch") or red_count > 0 or final_cat == "非主品类":
        review_priority = "high"
    elif s2_grade in ("A", "B"):
        review_priority = "medium"
    else:
        review_priority = "low"

    # Build human-friendly gate objects for UI gate strip
    gates = [
        {
            "key": "codeVerified",
            "passed": gate_code_ab,
            "label": (
                "官网完整号" if s2_grade == "A"
                else "权威渠道完整号" if s2_grade == "B"
                else "同款推导（非完整号）" if s2_grade == "C"
                else "未查到权威货号"
            ) if final_cat != "非主品类" else "已改判非主品类",
        },
        {
            "key": "refImageValid",
            "passed": gate_ref_valid,
            "label": (
                "参考图有效" if gate_ref_valid
                else "参考图抓偏已作废" if ref_qual == "unusable"
                else "无来源参考图"
            ),
        },
        {
            "key": "dualImageMatch",
            "passed": gate_dual_match,
            "label": (
                "双图外观一致" if gate_dual_match
                else "实拍图疑似错绑" if pm == "wrong_photo"
                else "实拍图变种不符" if pm == "variant_mismatch"
                else "单图与文本一致" if gate_photo_match
                else "无实拍图"
            ),
        },
        {
            "key": "noS1S2Conflict",
            "passed": gate_no_conflict,
            "label": (
                "源库与查证无矛盾" if gate_no_conflict
                else f"{red_count + yellow_count} 项与源库有差异"
            ),
        },
    ]

    ref_images_out = [
        {
            "filename": rf.get("filename") or "",
            "domain": rf.get("domain") or "",
            "origDim": rf.get("origDim") or "",
            "pageUrl": rf.get("page_url") or "",
            "sourceUrl": rf.get("url") or "",
        }
        for rf in (s2.get("validated_ref_images") or [])[:2]
        if rf.get("filename")
    ]

    v3_audit = {
        "pipelineVersion": PIPELINE_VERSION,
        "evidenceGrade": s2_grade,
        "reviewStatus": review_status,
        "reviewPriority": review_priority,
        "searchQuery": str(s1.get("search_query") or ""),
        "cacheHit": bool(s2.get("cacheHit")),
        "gates": gates,
        "photoMatch": pm,
        "photoMatchReason": str(s3.get("photo_match_reason") or ""),
        "refImageQuality": ref_qual,
        "refComparison": str(s3.get("ref_comparison") or ""),
        "visualSummary": str(s3.get("visual_summary") or ""),
        "visionMode": mode,
        "refImages": ref_images_out,
        "sources": list(s2.get("sources") or [])[:6],
        "verificationNote": str(s2.get("verification_note") or ""),
        "auditFields": audit_fields,
        "counts": {
            "red": red_count,
            "yellow": yellow_count,
            "green": green_count,
            "missing": missing_count,
            "totalReviewable": red_count + yellow_count,
        },
        "humanReview": None,
    }

    return {
        "finalCategory": final_cat,
        "evidenceGrade": s2_grade,
        "reviewStatus": review_status,
        "reviewPriority": review_priority,
        "attributes": pi_attributes,
        "v3Audit": v3_audit,
        "imageTriggered": bool(s3.get("triggered")),
    }
