"""Single-pass WeMM-Ecom-35B multimodal joint extraction & strict per-slot visual conflict audit.

Design invariants:
- Zero upfront standard lexicon filtering / substring collapse (keeps accurate domain terms raw).
- Zero pre-CPU heuristic routing or regex scanning.
- Image resized to long-edge <= 1024px (JPEG 92, white background for alpha PNGs) with graceful pure-text fallback.
- Strict per-slot audit mode outputs top visual summary + per-attribute text_value/image_value comparison
  to maximize visual conflict recall while omitting null/empty fields.
- Deterministic post-guardrails guarantee zero hallucinated hidden/numeric specs from image_direct,
  zero platform placeholder noise, clean color tokens without trailing '金属', and clean shoe shaft_height.
- Model knowledge inferences stay strictly isolated in `trace.singlePassVlm.knowledgeHints`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import time
from typing import Any, Mapping

import httpx
from PIL import Image, ImageOps

from product_intel.model_client import ModelClient, ModelClientError, ModelTruncationError
from product_intel.parsers import normalize_alias_key
from product_intel.replay_bundle import logical_call_scope, sha256_json
from product_intel.v4_m2_release import CompiledM2Release
from product_intel.v4_profile import CompiledV4Profile
from product_intel.v4_router import format_listing_for_prompt


SINGLE_PASS_CATEGORY_SCHEMA: dict[str, list[tuple[str, str]]] = {
    "腕表": [
        # 基础 (6)
        ("brand", "品牌"),
        ("series", "系列"),
        ("model_code", "型号"),
        ("sex", "性别"),
        ("style", "风格"),
        ("origin", "产地"),
        # 表壳与表镜 (15)
        ("case_shape", "表壳形状"),
        ("case_diameter_mm", "表径"),
        ("case_thickness_mm", "表壳厚度"),
        ("lug_width_mm", "表耳间距"),
        ("case_material", "表壳材质"),
        ("case_craft", "表壳工艺"),
        ("case_color", "表壳颜色"),
        ("bezel_material", "表圈材质"),
        ("bezel_style", "表圈款式"),
        ("crystal_material", "表镜"),
        ("case_back", "表底"),
        ("crown_type", "表冠类型"),
        ("crown_material", "表冠材质"),
        ("water_resistance", "防水"),
        ("weight", "重量"),
        # 表盘 (10)
        ("dial_shape", "表盘形状"),
        ("dial_color", "表盘颜色"),
        ("dial_material", "表盘材质"),
        ("dial_finish", "表盘处理"),
        ("dial_marker", "时标"),
        ("hands", "指针"),
        ("minute_track", "分钟刻度"),
        ("display_type", "显示类型"),
        ("small_seconds", "小秒盘"),
        ("date_window", "日历窗"),
        # 机芯与功能 (6)
        ("movement_type", "机芯类型"),
        ("movement_model", "机芯型号"),
        ("power_reserve", "动力储备"),
        ("frequency", "振频"),
        ("jewel_count", "宝石数"),
        ("functions", "功能"),
        # 表带 (6)
        ("strap_color", "表带颜色"),
        ("strap_material", "表带材质"),
        ("strap_width_mm", "表带宽度"),
        ("buckle_type", "表扣类型"),
        ("buckle_material", "表扣材质"),
        ("buckle_color", "表扣颜色"),
    ],
    "鞋靴": [
        # 基础 (7)
        ("brand", "品牌"),
        ("series", "系列"),
        ("model_code", "型号"),
        ("sex", "性别"),
        ("shoe_style", "鞋靴款式"),
        ("season", "季节"),
        ("origin", "产地"),
        # 鞋面与外观 (7)
        ("color", "颜色"),
        ("upper_material", "鞋面材质"),
        ("lining_material", "内衬"),
        ("toe_shape", "鞋头形状"),
        ("shaft_height", "帮高"),
        ("fastening", "固定方式"),
        ("logo", "Logo"),
        # 鞋跟与鞋底 (7)
        ("heel_type", "鞋跟类型"),
        ("heel_height", "鞋跟高度"),
        ("heel_decor", "鞋跟装饰"),
        ("platform_height", "前掌厚度"),
        ("outsole_material", "外底材质"),
        ("outsole_structure", "外底结构"),
        ("outsole_logo", "外底标志"),
        # 尺码与实测 (4)
        ("shoe_size", "尺码"),
        ("insole_length", "鞋垫长度"),
        ("insole_forefoot_width", "鞋垫前部宽度"),
        ("weight", "重量"),
    ],
    "箱包": [
        # 基础 (8)
        ("brand", "品牌"),
        ("series", "系列"),
        ("model_code", "型号"),
        ("sex", "性别"),
        ("bag_style", "箱包款式"),
        ("bag_silhouette", "版型"),
        ("production_year", "生产年份"),
        ("origin", "产地"),
        # 材质与结构 (10)
        ("color", "颜色"),
        ("exterior_material", "外部材质"),
        ("pattern", "图案"),
        ("lining_material", "内衬"),
        ("hardware_color", "五金颜色"),
        ("closure_type", "开合方式"),
        ("interior_pockets", "内袋"),
        ("exterior_pockets", "外袋"),
        ("strap", "肩带"),
        ("carry_way", "背法"),
        # 尺寸与重量 (7)
        ("size_class", "尺寸档"),
        ("length_cm", "长度"),
        ("height_cm", "高度"),
        ("depth_cm", "深度"),
        ("strap_drop_cm", "肩带垂直长度"),
        ("strap_adjust_range", "肩带调节范围"),
        ("weight", "重量"),
    ],
    "首饰/饰品": [
        # 基础 (9)
        ("brand", "品牌"),
        ("series", "系列"),
        ("model_code", "型号"),
        ("sex", "性别"),
        ("jewelry_category", "首饰品类"),
        ("spec_size", "规格"),
        ("jewelry_style", "款式"),
        ("motif", "设计元素"),
        ("origin", "产地"),
        # 材质与颜色 (5)
        ("main_material", "主体材质"),
        ("metal_purity", "贵金属纯度"),
        ("metal_color", "金属颜色"),
        ("decor_craft", "装饰工艺"),
        ("decor_color", "装饰颜色"),
        # 宝石属性 (7)
        ("gemstone", "宝石种类"),
        ("gemstone_count", "宝石数量"),
        ("gemstone_carat", "宝石总重"),
        ("gemstone_color_grade", "宝石色级"),
        ("gemstone_clarity", "宝石净度"),
        ("gemstone_cut", "切工类型"),
        ("setting_type", "镶嵌方式"),
        # 尺寸与结构 (8)
        ("clasp_type", "搭扣类型"),
        ("ring_or_size", "圈号"),
        ("chain_length_cm", "链长"),
        ("chain_thickness", "链条粗细"),
        ("adjust_positions", "可调档位"),
        ("motif_length_mm", "主图案长度"),
        ("motif_width_mm", "主图案宽度"),
        ("metal_weight", "金属重量"),
    ],
    "服装": [
        # 基础 (8)
        ("brand", "品牌"),
        ("series", "系列"),
        ("model_code", "型号"),
        ("sex", "性别"),
        ("apparel_style", "服装款式"),
        ("season", "季节"),
        ("fit_type", "版型松紧"),
        ("origin", "产地"),
        # 外观与结构 (14)
        ("color", "颜色"),
        ("pattern", "图案"),
        ("neckline", "领型"),
        ("sleeve_type", "袖长类型"),
        ("shoulder_design", "肩部设计"),
        ("closure_type", "开合方式"),
        ("placket", "门襟"),
        ("button_count", "纽扣数量"),
        ("pockets", "口袋"),
        ("collar_craft", "领口工艺"),
        ("cuff_craft", "袖口工艺"),
        ("hem_craft", "下摆工艺"),
        ("logo", "Logo"),
        ("patchwork_design", "拼接设计"),
        # 面料属性 (6)
        ("main_fabric", "主面料"),
        ("secondary_fabric", "拼接面料"),
        ("fiber_composition", "纤维百分比"),
        ("fabric_weave", "面料组织"),
        ("elasticity", "弹性"),
        ("care_instructions", "洗护要求"),
        # 尺码与实测 (5)
        ("apparel_size", "尺码"),
        ("chest_cm", "胸围"),
        ("garment_length_cm", "衣长"),
        ("shoulder_width_cm", "肩宽"),
        ("sleeve_length_cm", "实测袖长"),
    ],
}

SINGLE_PASS_ATTR_LABELS: dict[str, str] = {
    "category": "品类",
    **{code: label for attrs in SINGLE_PASS_CATEGORY_SCHEMA.values() for code, label in attrs},
}

SINGLE_PASS_NEW_ATTR_DEFS: dict[str, list[dict[str, Any]]] = {
    cat: [
        {
            "code": code,
            "label": label,
            "valueType": (
                "identifier" if code in ("model_code", "movement_model")
                else "numeric" if code.endswith(("_mm", "_cm")) or code in (
                    "water_resistance", "power_reserve", "frequency", "jewel_count", "weight",
                    "metal_weight", "insole_length", "insole_forefoot_width", "platform_height",
                    "gemstone_carat", "gemstone_count", "button_count",
                )
                else "text"
            ),
            "sortOrder": (idx + 1) * 10,
            "imagePolicy": "never",
        }
        for idx, (code, label) in enumerate(attrs)
        if code not in ("brand", "series", "model_code", "sex")
    ]
    for cat, attrs in SINGLE_PASS_CATEGORY_SCHEMA.items()
}

AHS_SKU_SPU_DEFAULT_TEXT_FIELDS: tuple[str, ...] = (
    "ahs_sku_name",
    "ahs_spu_name",
    "ahs_category_name",
    "ahs_brand_name",
    "ahs_series_name",
    "ahs_model_name",
    "ahs_model_clean_name",
)

VALID_CATEGORIES = frozenset((*SINGLE_PASS_CATEGORY_SCHEMA.keys(), "非主品类"))

_ATTR_SPEC_TEXT = "\n".join(
    f"- {cat}: " + "、".join(f"{lbl}({code})" for code, lbl in attrs)
    for cat, attrs in SINGLE_PASS_CATEGORY_SCHEMA.items()
)

_SHARED_BOUNDARY_RULES = f"""严格遵守以下边界：
1. **先看图再核对（visual）**：若有商品图片，先用一句话客观描述图片中实际出售的主体（品类、款式、颜色、材质、花纹、表盘/五金/开合细节），忽略赠品和包装盒；若无图片则简要写「无图，仅基于文本」。
2. **一级品类**：从 腕表、鞋靴、箱包、首饰/饰品、服装、非主品类 中按实际出售主体选择（围巾/墨镜/腰带/帽子/笔/挂件等配饰与空盒/配件一律归 非主品类，忽略赠品、包装盒）。
3. **输出规范（无死词库、保留专业原词、零空值）**：
   - 统一用规范**简体中文**，英文品牌与系列保留官方写法，K金统一大写（如 18K玫瑰金），**禁止直接照抄源表里的英文颜色或英文材质词**（禁用 Gold、Black、Round、Shoulder Bag、Nubuck leather、Alligator skin 等，必须翻译为规范中文如 磨砂牛皮、鳄鱼皮；EVA 等行业通行缩写除外）。
   - 完整保留文本里准确的专业原词（如 母牛皮、Togo牛皮、Saffiano皮革、精密陶瓷、水桶包、波士顿包、内缝 等），不压成模糊大类。
   - **单位与格式规范**：数值规格若文本带单位必须保留原单位（如 38.5mm、26×23×13cm、100m、55小时，文本本身裸数字则不猜单位）；`hardware_color`/`case_color`/`strap_color` 只写颜色词（如 银色、金色、玫瑰金色、间金、黑色、棕色），不带「金属」二字；`neckline` 仅用于上衣/外套/连衣裙，裤装半身裙的腰型不填 `neckline`；鞋靴只要图片可见跟型或帮高，即使 `shoe_style` 已含平底/长筒等字样，也须独立填出 `heel_height`、`shaft_height`（注意 `shaft_height` 只写低帮/中帮/高帮/中筒/高筒/过膝，绝不把平底/高跟等跟高词填进 `shaft_height`）。
   - **过滤平台占位噪词**：严禁把 编码款、芯片款、镭射款、常规、未知系列、字段待删、暂无、某某暂无、未知、无数据、默认尺寸、或孤立末尾 F 填进型号/系列/尺寸档/圈号。
   - **没有值的属性直接省略**，绝对不要输出空字符串或 null。
4. **外观直见属性全部放开看图（e = "image_direct"）**：
   - 文本未写但图片肉眼直接可见的属性，用最准确的电商中文词输出：主颜色、款式、图案/花纹（老花、棋盘格、菱格、编织、条纹、格纹、纯色、满印Logo、印花、撞色拼接等）、开合方式（翻盖、拉链、抽绳、锁扣、敞口等）、五金颜色、表壳颜色、表带颜色、表盘颜色、表盘材质（珍珠母贝/碳纤维/陨石/放射纹/珐琅等清晰可见或文本标明特征）、表盘形状、表盘时标/镶钻（条钉、罗马数字、阿拉伯数字、钻刻、无刻度等）、造型/元素（四叶草、蛇头、双心、钉子、美杜莎、绳结、字母徽标、素圈等）、领型（仅上装/裙装）、袖长、跟高、帮高、表带/表圈/表壳/包身可见材质（如 精密陶瓷、橡胶、牛仔布、涂层帆布、帆布、皮革、鳄鱼纹压花皮革、编织织物、金属、镶钻表圈 等）、盘面清晰可见功能（日期显示、计时、小秒针、月相、陀飞轮、镂空、星期显示等）、有无宝石镶嵌及明显可见宝石特征。
   - **视觉诚实原则**：肉眼看图无法确认贵金属纯度（镀金 vs 实心18K金、精钢 vs 白金/铂金）或动物皮种（鳄鱼纹压花牛皮 vs 真鳄鱼皮）或宝石真伪时，颜色归颜色槽（如 `case_color=玫瑰金色`），材质槽只写可见外观（如 金属、玫瑰金色金属、银色金属、鳄鱼纹压花皮革、透明晶石），严禁看图硬猜 18K玫瑰金、铂金、真鳄鱼皮、天然钻石！
   - 若图片清晰印有文字（如表盘印 AUTOMATIC / QUARTZ / SPRING DRIVE），可视为 `image_direct` 提取；严禁编造图上未印出的机芯型号。
5. **严禁靠模型记忆/惯例编造硬规格与不可见细节**：
   - 以下属性**只能来自原始文本**（或图面清晰印字），文本未写必须直接省略，严禁靠型号/系列/品类惯例猜：
     `model_code`、`movement_model`、`case_diameter_mm`、`case_thickness_mm`、`dimensions_cm`、`water_resistance`、`power_reserve`、`season_year`、`apparel_size`、`shoe_size`、`ring_or_size`、`crystal_material`、`sex`、未拍到背面的 `buckle_type`。
   - 严禁把标题中的尺寸小数（如 24.13、15.5）填成型号。
6. **逐槽严审图文一致性与冲突检测**：
   - `e` 必须严格从以下 4 个英文标识中选一个（绝对不要把英文标识写进 `v`）：
     - `text_confirmed`：文本提取且与图片外观核验一致
     - `text_only`：文本提取，但图片无法肉眼验证或无图（如防水米数、机芯型号、表径/尺寸数字、金属纯度、年份季别、尺码、仅文本写的性别等）
     - `image_direct`：文本未写，从图片外观或清晰印字直接识别
     - `conflict`：文本与图片存在**明确、实质性视觉矛盾**（颜色明显不符、材质明显不符如牛皮/漆皮实图是牛仔布或LV老花涂层帆布或精钢实图是精密陶瓷、品类/款式挂错如戒指实图是吊坠/腰包实图是洗漱包/手提包实图是抽绳水桶包/首饰实图是包或帽子、银色精钢文本但图明显玫瑰金色或间金、圆盘写方盘、机芯文字矛盾等），同时必须写入 `conflicts` 数组。
   - **冲突误报红线**：图片无法验证的属性（如机芯型号、防水深度、金属纯度）绝不报冲突；表针遮挡字母或字体细微变形绝不报品牌拼写冲突。
7. **知识库参考隔离（hints）**：
   - 文本缺失但结合品牌和图片高度确信的标志性系列/经典材质/宝石品种（如 梵克雅宝孔雀石、FRED Force 10、LV Monogram 涂层帆布），写入独立 `hints` 供运营参考，**绝对不要混入正式 `attributes`**！没把握则留空数组。

各品类目标属性（key 必须用括号内英文 code）：
{_ATTR_SPEC_TEXT}"""

STRICT_SYSTEM_PROMPT = f"""你是资深奢侈品与二手电商商品识别与审核专家。结合商品实拍图与原始文本，一次完成看图观察、全属性提取、看图直见补全与逐槽图文一致性严审。

{_SHARED_BOUNDARY_RULES}

逐槽严审要求：对每个已提取属性，先在 `t` 写文本原值（无则省略），再对外观可见槽位在 `i` 写图片直见值（不可见或无图则省略），比对 `t` 与 `i` 后确定最终值 `v` 和来源 `e`；凡 `t` 与 `i` 存在实质性视觉矛盾，必须标 `e="conflict"` 并写入 `conflicts`。

严格返回精简 JSON（无 markdown 围栏、无多余说明、无空属性、无 null 字段）：
{{
  "visual": "一句话客观描述图见主体（品类、款式、颜色、材质、细节）",
  "category": "一级品类",
  "attributes": {{
    "<attr_code>": {{"v": "最终值（多值用顿号分隔）", "e": "text_confirmed|text_only|image_direct|conflict", "t": "文本原值(有则写)", "i": "图见值(可见则写)"}}
  }},
  "conflicts": [
    {{"attr": "<attr_code>", "text": "文本值", "image": "图见值", "rec": "建议值", "reason": "简短原因"}}
  ],
  "hints": [
    {{"attr": "<attr_code>", "v": "知识参考值", "reason": "简短依据"}}
  ]
}}"""

FAST_SYSTEM_PROMPT = f"""你是资深奢侈品与二手电商商品识别与审核专家。结合商品实拍图与原始文本，一次完成看图观察、全属性提取、看图直见补全与图文一致性审核。

{_SHARED_BOUNDARY_RULES}

严格返回精简 JSON（无 markdown 围栏、无多余说明、无空属性）：
{{
  "visual": "一句话客观描述图见主体（品类、款式、颜色、材质、细节）",
  "category": "一级品类",
  "attributes": {{
    "<attr_code>": {{"v": "最终值（多值用顿号分隔）", "e": "text_confirmed|text_only|image_direct|conflict"}}
  }},
  "conflicts": [
    {{"attr": "<attr_code>", "text": "文本值", "image": "图见值", "rec": "建议值", "reason": "简短原因"}}
  ],
  "hints": [
    {{"attr": "<attr_code>", "v": "知识参考值", "reason": "简短依据"}}
  ]
}}"""

PLACEHOLDER_NOISE = frozenset({
    "", "none", "null", "n/a", "na", "未知", "未知系列", "暂无", "暂无名称", "无数据",
    "字段待删", "默认尺寸", "常规", "编码款", "芯片款", "镭射款", "-", "--", "—",
    "text_confirmed", "text_only", "image_direct", "conflict", "看图", "仅文本", "图文一致", "冲突",
})

BANNED_IMAGE_ONLY = frozenset({
    "model_code",
    "movement_model",
    "case_diameter_mm",
    "case_thickness_mm",
    "lug_width_mm",
    "water_resistance",
    "power_reserve",
    "frequency",
    "jewel_count",
    "weight",
    "metal_weight",
    "metal_purity",
    "gemstone_carat",
    "gemstone_color_grade",
    "gemstone_clarity",
    "chain_length_cm",
    "chain_thickness",
    "adjust_positions",
    "motif_length_mm",
    "motif_width_mm",
    "strap_width_mm",
    "insole_length",
    "insole_forefoot_width",
    "platform_height",
    "length_cm",
    "height_cm",
    "depth_cm",
    "strap_drop_cm",
    "strap_adjust_range",
    "chest_cm",
    "garment_length_cm",
    "shoulder_width_cm",
    "sleeve_length_cm",
    "fiber_composition",
    "care_instructions",
    "origin",
    "production_year",
    "season",
    "apparel_size",
    "shoe_size",
    "ring_or_size",
    "crystal_material",
    "buckle_type",
    "sex",
})

HEEL_WORDS_BLOCKED_IN_SHAFT = frozenset({
    "平底", "平跟", "低跟", "中跟", "高跟", "超高跟", "细高跟", "细跟", "粗跟", "厚底", "坡跟", "松糕底", "内增高",
})

WAIST_WORDS_BLOCKED_IN_NECKLINE = frozenset({
    "高腰", "中腰", "低腰", "松紧腰", "抽绳腰", "弹力腰", "系带腰",
})

# Attributes excluded from exact same-style fingerprint (SKU-level size/season & deep search-only specs)
SAME_STYLE_EXCLUDED_ATTRS = frozenset({
    "apparel_size",
    "shoe_size",
    "ring_or_size",
    "season",
    "production_year",
    "weight",
    "metal_weight",
    "frequency",
    "jewel_count",
    "lug_width_mm",
    "insole_length",
    "insole_forefoot_width",
    "chest_cm",
    "garment_length_cm",
    "shoulder_width_cm",
    "sleeve_length_cm",
})


def _parse_json_lenient(text: str) -> dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        parsed = json.loads(s)
    except Exception:
        start = s.find("{")
        end = s.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(s[start : end + 1])
        else:
            raise
    if not isinstance(parsed, dict):
        raise ValueError("Model JSON output must be an object")
    return parsed


async def fetch_image_for_single_pass(
    http_client: httpx.AsyncClient | None,
    url: str,
    *,
    max_edge: int = 1024,
    jpeg_quality: int = 92,
) -> tuple[str | None, dict[str, Any]]:
    """Fetch first product image, resize long-edge <= max_edge (JPEG 92, white bg), never fail record on dead URL."""
    audit: dict[str, Any] = {
        "url": url or None,
        "status": "no_url",
        "originalSize": None,
        "processedSize": None,
        "firstUse": False,
    }
    if not url:
        return None, audit
    clean_url = str(url).strip()
    if clean_url.lower().startswith("data:image/"):
        audit["status"] = "ok_inline"
        audit["firstUse"] = True
        return clean_url, audit

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=18.0, follow_redirects=True, trust_env=False)
    last_err = ""
    try:
        for attempt in range(3):
            try:
                resp = await client.get(
                    clean_url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    follow_redirects=True,
                    timeout=18.0,
                )
                if resp.status_code == 404:
                    audit["status"] = "http_404"
                    return None, audit
                if resp.status_code >= 500:
                    last_err = f"http_{resp.status_code}"
                    await asyncio.sleep(0.4 * (attempt + 1))
                    continue
                resp.raise_for_status()
                im = ImageOps.exif_transpose(Image.open(io.BytesIO(resp.content)))
                orig_size = [int(im.size[0]), int(im.size[1])]
                if im.mode in ("RGBA", "LA", "P"):
                    im = im.convert("RGBA")
                    bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
                    im = Image.alpha_composite(bg, im).convert("RGB")
                else:
                    im = im.convert("RGB")
                im.thumbnail((max_edge, max_edge))
                proc_size = [int(im.size[0]), int(im.size[1])]
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=jpeg_quality)
                data_url = f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
                audit.update(
                    status=f"ok_{proc_size[0]}x{proc_size[1]}",
                    originalSize=orig_size,
                    processedSize=proc_size,
                    firstUse=True,
                )
                return data_url, audit
            except Exception as exc:
                last_err = type(exc).__name__
                await asyncio.sleep(0.4 * (attempt + 1))
        audit["status"] = f"err_{last_err or 'unknown'}"
        return None, audit
    finally:
        if own_client:
            await client.aclose()


def _is_placeholder_value(attr_code: str, val: str) -> bool:
    low = val.strip().lower()
    if low in PLACEHOLDER_NOISE:
        return True
    if val.endswith("暂无") or val.endswith("未知") or val.startswith("暂无"):
        return True
    if attr_code in ("model_code", "ring_or_size", "size_class") and val.strip().upper() == "F":
        return True
    return False


def clean_single_pass_output(
    parsed: Mapping[str, Any],
    *,
    raw_text: str,
    used_image: bool,
) -> tuple[str, str, dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Sanitize raw VLM JSON into deterministic attributes, conflicts, and isolated hints."""
    visual_summary = str(parsed.get("visual") or "").strip()
    raw_cat = str(parsed.get("category") or "").strip()
    category = raw_cat if raw_cat in VALID_CATEGORIES else "非主品类"

    raw_attrs = parsed.get("attributes") if isinstance(parsed.get("attributes"), Mapping) else {}
    raw_conflicts = parsed.get("conflicts") if isinstance(parsed.get("conflicts"), list) else []
    raw_hints = parsed.get("hints") if isinstance(parsed.get("hints"), list) else []

    allowed_codes = {code for code, _ in SINGLE_PASS_CATEGORY_SCHEMA.get(category, ())}
    raw_lower = raw_text.lower()

    clean_attrs: dict[str, dict[str, Any]] = {}
    extra_hints: list[dict[str, Any]] = []

    for code, slot in raw_attrs.items():
        if not isinstance(slot, Mapping):
            continue
        k = str(code).strip()
        if not k or (allowed_codes and k not in allowed_codes):
            continue
        val = str(slot.get("v") if "v" in slot else (slot.get("value") or "")).strip()
        if _is_placeholder_value(k, val):
            continue

        et = str(slot.get("e") if "e" in slot else (slot.get("evidence_type") or "")).strip()
        t_val = str(slot.get("t") if "t" in slot else (slot.get("text_value") or "")).strip()
        i_val = str(slot.get("i") if "i" in slot else (slot.get("image_value") or "")).strip()
        if t_val.lower() in ("null", "none"):
            t_val = ""
        if i_val.lower() in ("null", "none"):
            i_val = ""

        # Color slot normalization: strip trailing '金属'
        if k in ("hardware_color", "case_color", "strap_color") and val.endswith("金属") and len(val) > 2:
            val = val[:-2]
        # Shaft height guard: block heel-height tokens accidentally placed in shaft_height
        if k == "shaft_height" and val in HEEL_WORDS_BLOCKED_IN_SHAFT:
            continue
        # Neckline guard: block waist terms accidentally placed in neckline
        if k == "neckline" and val in WAIST_WORDS_BLOCKED_IN_NECKLINE:
            continue

        if et in ("hint", "hints", "knowledge_hints", "image_knowledge", "知识参考"):
            extra_hints.append({"attr": k, "v": val, "reason": ""})
            continue

        # Normalize evidence_type
        et_norm = {
            "tc": "text_confirmed",
            "图文一致": "text_confirmed",
            "text_confirmed_by_image": "text_confirmed",
            "text_confirmed": "text_confirmed",
            "to": "text_only",
            "仅文本": "text_only",
            "text_only": "text_only",
            "id": "image_direct",
            "看图": "image_direct",
            "image_direct": "image_direct",
            "cf": "conflict",
            "冲突": "conflict",
            "text_conflict_with_image": "conflict",
            "conflict": "conflict",
        }.get(et, "text_only" if not used_image else "text_confirmed")

        if not used_image and et_norm in ("image_direct", "text_confirmed", "conflict"):
            et_norm = "text_only"

        # Deterministic guardrail: never accept model-guessed hidden/numeric specs from image_direct
        if et_norm == "image_direct" and k in BANNED_IMAGE_ONLY:
            nums = re.findall(r"[0-9]+(?:\.[0-9]+)?", val)
            if not (val.lower() in raw_lower or (nums and all(n in raw_lower for n in nums))):
                continue

        source = (
            "image"
            if et_norm == "image_direct"
            else "conflict"
            if et_norm == "conflict"
            else "text_and_image"
            if et_norm == "text_confirmed"
            else "text"
        )
        attr_slot: dict[str, Any] = {
            "code": k,
            "status": "ok",
            "value": val,
            "values": [p.strip() for p in val.split("、") if p.strip()] or [val],
            "rawValue": t_val or val,
            "source": source,
            "evidenceType": et_norm,
            "sourceField": "",
            "span": t_val or ("" if et_norm == "image_direct" else val),
        }
        if t_val:
            attr_slot["textValue"] = t_val
        if i_val:
            attr_slot["imageValue"] = i_val
        clean_attrs[k] = attr_slot

    clean_conflicts: list[dict[str, Any]] = []
    if used_image:
        seen_cf: set[tuple[str, str, str]] = set()
        for c in raw_conflicts:
            if not isinstance(c, Mapping):
                continue
            attr = str(c.get("attr") or "").strip()
            txt = str(c.get("text") if "text" in c else (c.get("text_value") or "")).strip()
            img = str(c.get("image") if "image" in c else (c.get("image_value") or "")).strip()
            rec = str(c.get("rec") if "rec" in c else (c.get("recommended") or img)).strip()
            reason = str(c.get("reason") or "").strip()
            if not attr or not (txt or img):
                continue
            # Never emit conflict on non-visual hidden specs
            if attr in ("movement_model", "water_resistance", "power_reserve", "crystal_material", "season_year"):
                continue
            cf_key = (attr, txt, img)
            if cf_key in seen_cf:
                continue
            seen_cf.add(cf_key)
            clean_conflicts.append({
                "attr": attr,
                "attrLabel": SINGLE_PASS_ATTR_LABELS.get(attr, attr),
                "text": txt,
                "image": img,
                "rec": rec,
                "reason": reason,
            })
            # Ensure attribute slot reflects conflict status when present
            if attr in clean_attrs:
                clean_attrs[attr]["evidenceType"] = "conflict"
                clean_attrs[attr]["source"] = "conflict"
                if txt and not clean_attrs[attr].get("textValue"):
                    clean_attrs[attr]["textValue"] = txt
                if img and not clean_attrs[attr].get("imageValue"):
                    clean_attrs[attr]["imageValue"] = img

    clean_hints: list[dict[str, Any]] = []
    seen_h: set[tuple[str, str]] = set()
    for h in [*raw_hints, *extra_hints]:
        if not isinstance(h, Mapping):
            continue
        hc = str(h.get("attr") or "").strip()
        hv = str(h.get("v") if "v" in h else (h.get("value") or "")).strip()
        if not hc or not hv or _is_placeholder_value(hc, hv) or hc in clean_attrs or (hc, hv) in seen_h:
            continue
        seen_h.add((hc, hv))
        clean_hints.append({
            "attr": hc,
            "attrLabel": SINGLE_PASS_ATTR_LABELS.get(hc, hc),
            "value": hv,
            "reason": str(h.get("reason") or "").strip(),
        })

    return category, visual_summary, clean_attrs, clean_conflicts, clean_hints


def _raw_group_entry(
    *,
    attr_code: str,
    canonical_name: str,
    raw_alias: str,
    scope_key: str = "",
) -> dict[str, Any]:
    norm_canon = normalize_alias_key(canonical_name) or canonical_name.strip().lower()
    natural_key = json.dumps(
        [attr_code, scope_key, "model_raw", norm_canon],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    group_code = hashlib.sha256(natural_key.encode("utf-8")).hexdigest()
    # In model_raw mode every normalized_alias MUST deterministically map 1:1 to its own group_code
    # so two items in the same chunk sharing raw source text (e.g. 'Cartier/卡地亚') with slightly
    # different canonical values never trigger a chunk alias collision.
    return {
        "attrCode": attr_code,
        "scopeKey": scope_key,
        "aliasScopeKey": scope_key,
        "groupCode": group_code,
        "naturalKeyJson": natural_key,
        "canonicalName": canonical_name,
        "status": "active",
        "valueType": "open_raw",
        "rawAlias": canonical_name,
        "normalizedAlias": norm_canon,
        "ruleKind": "model_raw",
        "isPendingOov": False,
    }


def apply_single_pass_raw_grouping(
    *,
    compiled: CompiledV4Profile,
    m2_release: CompiledM2Release | None,
    item_result: dict[str, Any],
) -> dict[str, Any]:
    """Build deterministic active raw groups with zero upfront standard lexicon clipping."""
    out = dict(item_result)
    if str(out.get("status") or "").lower() != "ok":
        return out

    attrs = out.get("attributes") if isinstance(out.get("attributes"), Mapping) else {}
    groups_out: dict[str, Any] = {}
    brand_scope = ""
    brand_slot = attrs.get("brand")
    if isinstance(brand_slot, Mapping) and str(brand_slot.get("status") or "").lower() == "ok":
        bval = str(brand_slot.get("value") or "").strip()
        if bval:
            b_norm = normalize_alias_key(bval) or bval.lower()
            brand_scope = f"brand:{b_norm}"
            out["canonicalBrand"] = b_norm

    for code, slot in attrs.items():
        if not isinstance(slot, Mapping) or str(slot.get("status") or "").lower() != "ok":
            continue
        val = str(slot.get("value") or "").strip()
        if not val:
            continue
        vals = [str(x).strip() for x in (slot.get("values") or [val]) if str(x).strip()]
        scope_key = brand_scope if code == "series" and brand_scope else ""
        if len(vals) > 1:
            entries = [
                _raw_group_entry(attr_code=code, canonical_name=sub, raw_alias=sub, scope_key=scope_key)
                for sub in dict.fromkeys(vals)
            ]
            groups_out[code] = {"items": entries, "pending": []}
        else:
            raw_al = str(slot.get("rawValue") or val).strip() or val
            groups_out[code] = _raw_group_entry(
                attr_code=code,
                canonical_name=vals[0],
                raw_alias=raw_al,
                scope_key=scope_key,
            )

    out["groups"] = groups_out
    if m2_release is not None:
        out["m2ReleaseId"] = m2_release.release_id
        out["m2ReleaseDigest"] = m2_release.release_digest
    out["m2RuleFilledAttrs"] = []
    return out


async def extract_single_pass_vlm(
    *,
    compiled: CompiledV4Profile,
    record_id: str,
    source_dataset: str,
    field_texts: Mapping[str, str],
    images: list[str],
    content_hash: str,
    model_client: ModelClient,
    http_client: httpx.AsyncClient | None = None,
    sem_primary: asyncio.Semaphore | None = None,
    use_images: bool = True,
    job_id: str | None = None,
    audit_mode: str = "strict",
    image_max_edge: int = 1024,
) -> dict[str, Any]:
    """Run one multimodal single-pass WeMM-Ecom-35B extraction + visual conflict audit."""
    t0 = time.perf_counter()
    listing = format_listing_for_prompt(dict(field_texts))
    first_url = images[0] if (use_images and images) else ""
    image_data_url: str | None = None
    image_audit: dict[str, Any] = {
        "url": first_url or None,
        "status": "disabled" if not use_images else "no_url",
        "originalSize": None,
        "processedSize": None,
        "firstUse": False,
    }
    if first_url:
        image_data_url, image_audit = await fetch_image_for_single_pass(
            http_client,
            first_url,
            max_edge=max(256, int(image_max_edge or 1024)),
        )

    used_image = bool(image_data_url)
    system_prompt = STRICT_SYSTEM_PROMPT if audit_mode != "fast" else FAST_SYSTEM_PROMPT
    if used_image and image_data_url is not None:
        user_content: Any = [
            {"type": "image_url", "image_url": {"url": image_data_url}},
            {"type": "text", "text": f"商品原始文本字段：\n{listing}"},
        ]
    else:
        user_content = f"（注意：商品无可用实拍图，请仅基于文本提取，所有属性标注 text_only，不要编造冲突）\n商品原始文本字段：\n{listing}"

    max_tokens = 2600 if audit_mode != "fast" else 1800
    call_tracker = {
        "calls9bText": 0,
        "calls9bVisual": 0,
        "calls4b": 0,
        "calls4bText": 0,
        "calls4bImage": 0,
    }

    async def _invoke(scope_name: str, freq_pen: float | None = None):
        with logical_call_scope(scope_name):
            return await model_client.chat_completion(
                static_system_prompt=system_prompt,
                user_content=user_content,
                tier="default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=max_tokens,
                response_format={"type": "json_object"},
                temperature_override=0.0,
                strict_mode=False,
                retry_on_truncation=False,
                frequency_penalty=freq_pen,
            )

    retried = False
    managed_client = hasattr(model_client, "register")

    async def _run_call():
        nonlocal retried
        try:
            return await _invoke("v4.text_extract", None)
        except ModelTruncationError:
            if managed_client:
                raise
            retried = True
            return await _invoke("v4.text_extract_retry", 0.2)

    if sem_primary is not None:
        async with sem_primary:
            res_msg = await _run_call()
    else:
        res_msg = await _run_call()

    if used_image:
        call_tracker["calls9bVisual"] = 1
    else:
        call_tracker["calls9bText"] = 1

    raw_parsed = res_msg.parsedJson if isinstance(res_msg.parsedJson, dict) else _parse_json_lenient(res_msg.content)
    category, visual_summary, clean_attrs, conflicts, hints = clean_single_pass_output(
        raw_parsed,
        raw_text=listing,
        used_image=used_image,
    )

    branch = compiled.branches_by_category.get(category)
    if branch is not None:
        node_path = [
            {"nodeId": compiled.root_node_id, "name": "root", "depth": 0},
            {
                "nodeId": branch.node_id,
                "name": branch.name,
                "depth": 1,
                "routeAttrCode": branch.route_attr_code,
                "routeGroupName": branch.route_canonical_name,
                "terminal": bool(branch.terminal),
            },
        ]
    else:
        node_path = [{"nodeId": compiled.root_node_id, "name": "root", "depth": 0}]

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    single_pass_trace: dict[str, Any] = {
        "engine": "single_pass_vlm_v1",
        "auditMode": audit_mode,
        "imageMaxEdgePx": int(image_max_edge or 1024),
        "usedImage": used_image,
        "imageStatus": image_audit.get("status"),
        "origImageSize": image_audit.get("originalSize"),
        "processedImageSize": image_audit.get("processedSize"),
        "visualSummary": visual_summary,
        "conflicts": conflicts,
        "knowledgeHints": hints,
        "retried": retried,
    }
    trace: dict[str, Any] = {
        "engine": "v4",
        "disableCpuRules": True,
        "profileDigests": compiled.digests,
        "jobId": job_id,
        "calls": dict(call_tracker),
        "route": {
            "method": "model_image" if used_image else "model_text",
            "reason": "single_pass_vlm",
            "category": category,
            "calls4b": 0,
            "calls4bImage": 0,
            "calls4bText": 0,
        },
        "extract": {
            "terminal": category == "非主品类",
            "singlePassVlm": True,
        },
        "singlePassVlm": single_pass_trace,
    }
    if compiled.visual_contract is not None:
        vis_stub = {
            "version": compiled.visual_contract.version,
            "contractDigest": compiled.visual_contract.digest,
            "stage": "single_pass_vlm",
            "subject": "single_pass",
            "slots": {},
            "eligibleCodes": [],
            "image": image_audit,
        }
        trace["visual"] = vis_stub
        trace["visualEvidenceDigest"] = sha256_json(vis_stub)

    return {
        "recordId": record_id,
        "sourceDataset": source_dataset,
        "status": "ok",
        "category": category,
        "attributes": clean_attrs,
        "groups": {},
        "oovEvidences": [],
        "matchedNodePath": node_path,
        "calls": call_tracker,
        "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
        "contentHash": content_hash,
        "latencyMs": elapsed_ms,
        "trace": trace,
    }
