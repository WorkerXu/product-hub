"""Pure format normalization (R9.1) and deterministic open-value parsers (open_value_rules.json).

Aligned strictly with the official published v3 public files under `docs/attr-vocab/v3/`:
- `normalization_and_rules.json`: R9.1 `punct_map`, `tm_sentinel`, `test_vectors`, and R3.2 `placeholders`.
- `open_value_rules.json`: 10 open attributes (`model_code`, `movement_model`, and 8 A4 hard parameters)
  with their `eval_bucket`, `required_units`, `canonical_unit`, and `validation_regex`.

Key invariants:
1. Handle explicit `™` (`\\u2122`) BEFORE NFKC via private sentinel (default `U+E000`).
2. Execute NFKC, strip `®`, ASCII/Unicode lowercase, and apply exact `punct_map` from
   `normalization_and_rules.json` (including `×` -> `*`).
3. Collapse standalone `tm` bounded by non-[a-z0-9] via the same sentinel to `"tm"` — EXCEPT for
   `model_code`, where space-separated standalone ASCII `TM` segments (e.g. `AB 12 TM 34`) preserve
   segment boundaries per R4.4.
4. Preserve single spaces between ASCII words (`New Wave` != `NewWave`) and preserve `3ATM` / `HTM 100`.
5. Format normalization NEVER performs semantic synonym substitution or hypernym collapse.
6. Open-value parsers use exact `Decimal` arithmetic, preserve multi-axis order, require declared
   units where mandated, and validate against `open_value_rules.json` `validation_regex`.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
import unicodedata
from typing import Any, Iterable, Mapping

NORMALIZATION_VERSION = "R9.1"

HARD_PARAM_ATTRS: tuple[str, ...] = (
    "case_diameter_mm",
    "case_thickness_mm",
    "water_resistance",
    "power_reserve",
    "dimensions_cm",
    "season_year",
    "season",
    "ring_or_size",
)

OPEN_IDENTIFIER_ATTRS: tuple[str, ...] = (
    "model_code",
    "movement_model",
)

ALL_OPEN_VALUE_ATTRS: tuple[str, ...] = HARD_PARAM_ATTRS + OPEN_IDENTIFIER_ATTRS

# Exact R9.1 punct_map from docs/attr-vocab/v3/normalization_and_rules.json
DEFAULT_PUNCT_MAP: dict[str, str] = {
    "，": ",",
    "、": ",",
    "；": ";",
    "：": ":",
    "。": ".",
    "（": "(",
    "）": ")",
    "【": "[",
    "】": "]",
    "“": '"',
    "”": '"',
    "「": '"',
    "」": '"',
    "‘": "'",
    "’": "'",
    "—": "-",
    "–": "-",
    "－": "-",
    "−": "-",
    "•": "·",
    "・": "·",
    "∙": "·",
    "／": "/",
    "＋": "+",
    "＊": "*",
    "×": "*",
}

# Exact R9.1 trad_to_simp_map (v3.0.2) from docs/attr-vocab/v3/normalization_and_rules.json
DEFAULT_TRAD_TO_SIMP_MAP: dict[str, str] = {
    "紅": "红", "綠": "绿", "藍": "蓝", "黃": "黄", "銀": "银",
    "淺": "浅", "軍": "军", "櫻": "樱", "檸": "柠", "靑": "青",
    "蒼": "苍", "緋": "绯", "絳": "绛", "瑪": "玛", "寶": "宝",
    "蘭": "兰", "烏": "乌", "蝦": "虾", "檳": "槟", "鏽": "锈",
    "銹": "锈", "亞": "亚", "霧": "雾", "煙": "烟", "漸": "渐",
    "變": "变", "雙": "双", "純": "纯", "螢": "荧", "艶": "艳",
    "豔": "艳", "鮮": "鲜", "濁": "浊", "潔": "洁", "淨": "净",
    "濃": "浓", "麗": "丽", "鬱": "郁", "蓮": "莲", "薔": "蔷",
    "鹽": "盐", "楓": "枫", "樺": "桦", "紺": "绀", "縹": "缥",
    "鋼": "钢", "鐵": "铁", "鐡": "铁", "銅": "铜", "鋁": "铝",
    "鈦": "钛", "釱": "钛", "銠": "铑", "鉑": "铂", "鉻": "铬",
    "鎳": "镍", "鎢": "钨", "鈀": "钯", "鋅": "锌", "錫": "锡",
    "錳": "锰", "鎂": "镁", "鑽": "钻", "鉆": "钻", "琺": "珐",
    "瑯": "琅", "琿": "珲", "貓": "猫", "貝": "贝", "樹": "树",
    "膠": "胶", "矽": "硅", "纖": "纤", "維": "维", "絲": "丝",
    "絨": "绒", "綢": "绸", "緞": "缎", "錦": "锦", "綸": "纶",
    "滌": "涤", "龍": "龙", "萊": "莱", "紡": "纺", "紗": "纱",
    "織": "织", "編": "编", "針": "针", "繡": "绣", "網": "网",
    "苧": "苎", "綿": "绵", "豬": "猪", "馬": "马", "駝": "驼",
    "鴕": "鸵", "鳥": "鸟", "鵝": "鹅", "鴨": "鸭", "鱷": "鳄",
    "魚": "鱼", "鮫": "鲛", "鯊": "鲨", "犢": "犊", "軟": "软",
    "啞": "哑", "拋": "抛", "顆": "颗", "壓": "压", "紋": "纹",
    "條": "条", "塗": "涂", "層": "层", "鍍": "镀", "鑲": "镶",
    "鏤": "镂", "絎": "绗", "縫": "缝", "碸": "砜", "納": "纳",
    "緹": "缇", "質": "质", "屬": "属", "礦": "矿", "閃": "闪",
    "澤": "泽", "蠟": "蜡", "氈": "毡", "紙": "纸", "蠎": "蟒",
    "錶": "表", "鍊": "链", "鏈": "链", "裝": "装", "襪": "袜",
    "褲": "裤", "襯": "衬", "領": "领", "夾": "夹", "風": "风",
    "衛": "卫", "連": "连", "單": "单", "郵": "邮", "機": "机",
    "錢": "钱", "長": "长", "摺": "折", "疊": "叠", "開": "开",
    "關": "关", "閉": "闭", "鎖": "锁", "帶": "带", "飾": "饰",
    "掛": "挂", "墜": "坠", "環": "环", "釘": "钉", "圏": "圈",
    "鐲": "镯", "頸": "颈", "頭": "头", "腳": "脚", "細": "细",
    "寬": "宽", "寛": "宽", "圓": "圆", "橢": "椭", "鏡": "镜",
    "陽": "阳", "學": "学", "漁": "渔", "禮": "礼", "圍": "围",
    "結": "结", "筆": "笔", "盤": "盘", "殼": "壳", "蓋": "盖",
    "邊": "边", "動": "动", "時": "时", "計": "计", "碼": "码",
    "問": "问", "飛": "飞", "輪": "轮", "萬": "万", "曆": "历",
    "歷": "历", "顯": "显", "區": "区", "兩": "两", "間": "间",
    "潛": "潜", "劃": "划", "頻": "频", "電": "电", "儲": "储",
    "標": "标", "誌": "志", "羅": "罗", "數": "数", "無": "无",
    "點": "点", "侶": "侣", "對": "对", "簡": "简", "約": "约",
    "復": "复", "複": "复", "經": "经", "運": "运", "閒": "闲",
    "閑": "闲", "務": "务", "華": "华", "輕": "轻", "強": "强",
    "調": "调", "節": "节", "轉": "转", "溫": "温", "濕": "湿",
    "測": "测", "漲": "涨", "範": "范", "攝": "摄", "視": "视",
    "體": "体", "鈕": "钮", "補": "补", "償": "偿", "氣": "气",
    "燈": "灯", "齡": "龄", "彎": "弯", "實": "实", "內": "内",
    "裡": "里", "裏": "里", "頂": "顶", "側": "侧", "鐘": "钟",
    "雲": "云", "葉": "叶", "熱": "热", "涼": "凉", "東": "东",
    "鬆": "松", "後": "后", "製": "制", "發": "发", "髮": "发",
    "麵": "面", "臺": "台", "隻": "只", "適": "适", "係": "系",
    "繫": "系", "書": "书", "畫": "画", "寫": "写", "讀": "读",
    "樂": "乐", "聲": "声", "響": "响", "韻": "韵", "創": "创",
    "藝": "艺", "術": "术", "傳": "传", "襲": "袭", "統": "统",
    "極": "极", "緻": "致", "優": "优", "貴": "贵", "現": "现",
    "恆": "恒", "員": "员", "陸": "陆", "門": "门", "個": "个",
    "樣": "样", "類": "类", "錯": "错", "雜": "杂", "總": "总",
    "與": "与", "為": "为", "於": "于", "從": "从", "應": "应",
    "該": "该", "當": "当", "過": "过", "還": "还", "進": "进",
    "戀": "恋", "愛": "爱", "纈": "缬", "級": "级", "傑": "杰",
    "師": "师", "奧": "奥", "別": "别", "圖": "图", "灣": "湾",
    "峽": "峡", "鰭": "鳍", "國": "国", "際": "际", "聯": "联",
    "紀": "纪", "專": "专", "獨": "独", "億": "亿", "鳳": "凤",
    "龜": "龟", "獅": "狮", "鷹": "鹰", "獵": "猎", "鯨": "鲸",
    "楊": "杨", "蘇": "苏", "蘆": "芦", "葦": "苇", "蘋": "苹",
    "薑": "姜", "蔥": "葱", "麥": "麦", "穀": "谷", "藥": "药",
    "醬": "酱", "餅": "饼", "湯": "汤", "飯": "饭", "餃": "饺",
    "鎧": "铠", "劍": "剑", "槍": "枪", "彈": "弹", "幟": "帜",
    "鈴": "铃", "燭": "烛", "詩": "诗", "詞": "词", "賦": "赋",
    "劇": "剧", "夢": "梦", "歡": "欢", "悅": "悦", "壽": "寿",
    "慶": "庆", "賀": "贺", "緣": "缘", "親": "亲", "眾": "众",
    "會": "会", "離": "离", "歸": "归", "迴": "回", "繞": "绕",
    "證": "证", "據": "据", "驗": "验", "試": "试", "較": "较",
    "選": "选", "擇": "择", "絕": "绝", "縱": "纵", "橫": "横",
    "豎": "竖", "皺": "皱", "線": "线", "繩": "绳", "繪": "绘",
    "鰩": "鳐", "號": "号", "規": "规", "準": "准", "徑": "径",
    "釐": "厘",
}

DEFAULT_TM_SENTINEL = "\uE000"

DEFAULT_R91_TEST_VECTORS: tuple[dict[str, Any], ...] = (
    {"a": "Orbit™Line", "b": "OrbitTMLine", "expected_equal": True},
    {"a": "Orbit™Line", "b": "Orbit ＴＭ Line", "expected_equal": True},
    {"a": "3ATM", "b": "3A", "expected_equal": False},
    {"a": "New Wave", "b": "NewWave", "expected_equal": False},
    {"a": "１８Ｋ玫瑰金", "b": "18k玫瑰金", "expected_equal": True},
    {"a": "綠色手錶錶鍊", "b": "绿色手表表链", "expected_equal": True},
    {"a": "男裝大號長褲", "b": "男装大号长裤", "expected_equal": True},
    {"a": "藍寶石紅寶石黃金銀色", "b": "蓝宝石红宝石黄金银色", "expected_equal": True},
    {"a": "摺叠蚝式帶扣", "b": "折叠蚝式带扣", "expected_equal": True},
)

DEFAULT_RAW_PLACEHOLDERS: tuple[str, ...] = (
    "未知",
    "未知系列",
    "通用系列",
    "其他",
    "其他材质",
    "其他款式",
    "暂无",
    "暂无名称",
    "字段待删",
    "default",
    "默认尺寸",
    "待定",
    "null",
    "none",
    "n/a",
    "-",
    "—",
    "常规",
    "0",
    "0.00",
)

# Official R9.1 regexes (matching docs/attr-vocab/v3/normalization_and_rules.json & check_alignment.py)
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad\u2060]")
_EXPLICIT_TM_RE = re.compile(r"\s*™\s*")
_STANDALONE_TM_RE = re.compile(r"(?<![a-z0-9])\s*tm\s*(?![a-z0-9])")
_AROUND_PUNCT_RE = re.compile(r"\s*([,;:.()\[\]\"'\-·/+*])\s*")
_WHITESPACE_RE = re.compile(r"\s+")
_BETWEEN_ZH_EN_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[a-z0-9])|(?<=[a-z0-9])\s+(?=[\u4e00-\u9fff])")
_BETWEEN_ZH_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")

# Open-value parser helpers
_AXIS_SPLIT_RE = re.compile(r"\s*[×\*x]\s*")
_AXIS_SEG_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]*)$")
_SINGLE_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z\u4e00-\u9fff]+)$")

_YEAR_RE = re.compile(r"^((?:19|20)\d{2})年?$")
_SEASON_YEAR_SUFFIX_SWAP_RE = re.compile(r"^(\d{2})(ss|fw)$")
_CHINESE_SINGLE_SEASON_CANON: dict[str, str] = {
    "春": "春季",
    "春季": "春季",
    "夏": "夏季",
    "夏季": "夏季",
    "秋": "秋季",
    "秋季": "秋季",
    "冬": "冬季",
    "冬季": "冬季",
}
_RING_UNIT_SPACE_RE = re.compile(r"(?<=\d)\s+(?=(?:号|码|cm|厘米|mm|毫米|寸|英寸|in)$)")
_RING_MEASURE_RE = re.compile(r"^(\d+(?:\.\d+)?)(号|码|cm|厘米|mm|毫米|寸|英寸|in)?$")

_MODEL_TRAILING_F_RE = re.compile(r"^(.+?)\s+f$")
_MOVEMENT_PREFIX_RE = re.compile(r"^(?:calibre|caliber|cal\.|cal(?=\s)|机芯型号)[\s:.]*")


def parse_unicode_codepoint(spec: str) -> str:
    """Parse a sentinel spec like `'U+E000'` or a single literal character."""
    s = str(spec or "").strip()
    if s.upper().startswith("U+"):
        return chr(int(s[2:], 16))
    if len(s) == 1:
        return s
    raise ValueError(f"Unsupported tm_sentinel specification: {spec!r}")


@dataclass(frozen=True, slots=True)
class NormalizationConfig:
    rule_id: str
    punct_map: dict[str, str]
    punct_table: dict[int, str]
    trad_to_simp_map: dict[str, str]
    trad_to_simp_table: dict[int, str]
    tm_sentinel: str
    test_vectors: tuple[dict[str, Any], ...]
    placeholders: frozenset[str]


def _build_normalization_config(
    *,
    rule_id: str,
    punct_map: Mapping[str, str],
    trad_to_simp_map: Mapping[str, str] | None = None,
    tm_sentinel: str,
    test_vectors: Iterable[Mapping[str, Any]],
    raw_placeholders: Iterable[str],
    verify_vectors: bool = True,
) -> NormalizationConfig:
    pm = {str(k): str(v) for k, v in punct_map.items()}
    pt = str.maketrans(pm)
    t2s = {str(k): str(v) for k, v in (trad_to_simp_map or {}).items()}
    t2s_tbl = str.maketrans(t2s)
    sentinel_char = parse_unicode_codepoint(tm_sentinel)
    vectors = tuple(dict(tv) for tv in test_vectors)

    # First construct config with temporary empty placeholders so we can normalize raw_placeholders
    tmp_cfg = NormalizationConfig(
        rule_id=str(rule_id),
        punct_map=pm,
        punct_table=pt,
        trad_to_simp_map=t2s,
        trad_to_simp_table=t2s_tbl,
        tm_sentinel=sentinel_char,
        test_vectors=vectors,
        placeholders=frozenset(),
    )
    norm_placeholders = frozenset(
        nk for nk in (normalize_format(p, config=tmp_cfg) for p in raw_placeholders) if nk
    )
    cfg = NormalizationConfig(
        rule_id=tmp_cfg.rule_id,
        punct_map=pm,
        punct_table=pt,
        trad_to_simp_map=t2s,
        trad_to_simp_table=t2s_tbl,
        tm_sentinel=sentinel_char,
        test_vectors=vectors,
        placeholders=norm_placeholders,
    )
    if verify_vectors:
        verify_normalization_test_vectors(cfg)
    return cfg


def verify_normalization_test_vectors(config: NormalizationConfig) -> None:
    """Run all test_vectors declared in `normalization_and_rules.json` against `normalize_format`."""
    failures: list[str] = []
    for idx, tv in enumerate(config.test_vectors):
        a = str(tv.get("a", ""))
        b = str(tv.get("b", ""))
        expected = bool(tv.get("expected_equal"))
        na = normalize_format(a, config=config)
        nb = normalize_format(b, config=config)
        actual = na == nb
        if actual != expected:
            failures.append(
                f"test_vectors[{idx}]: normalize({a!r})={na!r} vs normalize({b!r})={nb!r} "
                f"-> equal={actual}, expected={expected}"
            )
    if failures:
        raise ValueError("Normalization test vector check failed:\n- " + "\n- ".join(failures))


def load_normalization_config(rules_doc: Mapping[str, Any]) -> NormalizationConfig:
    """Build and verify a `NormalizationConfig` from `normalization_and_rules.json`."""
    algo = rules_doc.get("normalization_algorithm")
    if not isinstance(algo, Mapping):
        raise ValueError("normalization_and_rules.json missing 'normalization_algorithm' object.")
    rule_id = str(algo.get("rule_id") or "").strip()
    if not rule_id:
        raise ValueError("normalization_algorithm missing 'rule_id'.")
    punct_map = algo.get("punct_map")
    if not isinstance(punct_map, Mapping) or not punct_map:
        raise ValueError("normalization_algorithm missing non-empty 'punct_map'.")
    trad_to_simp_map = algo.get("trad_to_simp_map") or {}
    if not isinstance(trad_to_simp_map, Mapping):
        raise ValueError("normalization_algorithm 'trad_to_simp_map' must be a mapping.")
    tm_sentinel = str(algo.get("tm_sentinel") or "").strip()
    if not tm_sentinel:
        raise ValueError("normalization_algorithm missing 'tm_sentinel'.")
    vectors = algo.get("test_vectors")
    if not isinstance(vectors, list) or not vectors:
        raise ValueError("normalization_algorithm missing non-empty 'test_vectors'.")

    # Extract R3.2 placeholders from rules registry if present
    raw_placeholders: list[str] = list(DEFAULT_RAW_PLACEHOLDERS)
    raw_rules = rules_doc.get("rules")
    if isinstance(raw_rules, list):
        for r in raw_rules:
            if isinstance(r, Mapping) and r.get("rule_id") == "R3.2":
                params = r.get("params")
                if isinstance(params, Mapping) and isinstance(params.get("placeholders"), list):
                    raw_placeholders = [str(x) for x in params["placeholders"]]
                break

    return _build_normalization_config(
        rule_id=rule_id,
        punct_map=punct_map,
        trad_to_simp_map=trad_to_simp_map,
        tm_sentinel=tm_sentinel,
        test_vectors=vectors,
        raw_placeholders=raw_placeholders,
        verify_vectors=True,
    )


@dataclass(frozen=True, slots=True)
class OpenValueRule:
    attr_code: str
    eval_bucket: str  # "A4" | "A2/A3"
    categories: tuple[str, ...]
    evidence_policy: str
    rule_refs: tuple[str, ...]
    validation_regex: re.Pattern[str]
    validation_regex_raw: str
    required_units: tuple[str, ...] = ()
    canonical_unit: str | None = None
    canonical_example: str = ""


DEFAULT_OPEN_VALUE_RULES_SPEC: dict[str, dict[str, Any]] = {
    "model_code": {
        "eval_bucket": "A2/A3",
        "categories": ["腕表", "箱包", "首饰/饰品", "服装", "鞋靴", "配饰"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.3", "R4.4", "R9.1"],
        "validation_regex": r"^(?=.*[a-z0-9])[a-z0-9][a-z0-9 ./\-_]*[a-z0-9]$|^[a-z0-9]{2,}$",
        "canonical_example": "126610LN-0001 / AS1160 B04852 94305",
    },
    "movement_model": {
        "eval_bucket": "A2/A3",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R4.5", "R9.2"],
        "validation_regex": r"^[a-z0-9][a-z0-9 ./\-_]*$",
        "canonical_example": "Cal.3235 -> 3235",
    },
    "case_diameter_mm": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["mm", "毫米"],
        "canonical_unit": "mm",
        "validation_regex": r"^\d+(?:\.\d+)?(?:\*\d+(?:\.\d+)?)?\s*(?:mm|毫米)$",
        "canonical_example": "40mm / 32.5*24mm",
    },
    "case_thickness_mm": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["mm", "毫米"],
        "canonical_unit": "mm",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:mm|毫米)$",
        "canonical_example": "11.8mm",
    },
    "water_resistance": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["m", "米", "ATM", "bar"],
        "canonical_unit": "m|atm|bar",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:m|米|atm|bar)$",
        "canonical_example": "30m / 100m / 3atm",
    },
    "power_reserve": {
        "eval_bucket": "A4",
        "categories": ["腕表"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2"],
        "required_units": ["h", "hr", "hrs", "小时", "日", "天"],
        "canonical_unit": "h|日|天",
        "validation_regex": r"^\d+(?:\.\d+)?\s*(?:h|hr|hrs|小时|日|天)$",
        "canonical_example": "70h / 3日",
    },
    "dimensions_cm": {
        "eval_bucket": "A4",
        "categories": ["箱包"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1", "R7.2", "R7.3"],
        "required_units": ["cm", "厘米", "mm", "毫米", "寸", "英寸"],
        "validation_regex": r"^\d+(?:\.\d+)?(?:\*\d+(?:\.\d+)?){0,2}\s*(?:cm|厘米|mm|毫米|寸|英寸)$",
        "canonical_example": "25*14*9cm / 26*17cm / 26寸",
    },
    "season_year": {
        "eval_bucket": "A4",
        "categories": ["箱包"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.1", "R7.1", "R7.2"],
        "validation_regex": r"^(?:(?:19|20)\d{2}年?|(?:ss|fw|pf|sc|ar|aw)\d{2}|\d{2}(?:ss|fw|c|p|s))$",
        "canonical_example": "2024 / FW25",
    },
    "season": {
        "eval_bucket": "A4",
        "categories": ["服装"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R7.1"],
        "validation_regex": r"^(?:(?:ss|fw|aw|pf)\d{2}|(?:20)?\d{2}(?:春夏|秋冬|早春|早秋|春|夏|秋|冬)|(?:早春|早秋|春夏|秋冬|[春夏秋冬]季?))$",
        "canonical_example": "FW25 / 冬季",
    },
    "ring_or_size": {
        "eval_bucket": "A4",
        "categories": ["首饰/饰品"],
        "evidence_policy": "text_or_structured_only",
        "rule_refs": ["R2.2", "R3.3", "R7.1"],
        "validation_regex": r"^(?:均码|f|\d+(?:\.\d+)?(?:号|码|cm|厘米|mm|毫米|寸|英寸|in)?)$",
        "canonical_example": "12号 / 45cm / 均码",
    },
}


def load_open_value_rules(open_doc: Mapping[str, Any]) -> dict[str, OpenValueRule]:
    """Load and compile all open-value rules from `open_value_rules.json`."""
    raw_open = open_doc.get("open_attributes")
    if not isinstance(raw_open, Mapping) or not raw_open:
        raise ValueError("open_value_rules.json missing non-empty 'open_attributes' object.")
    out: dict[str, OpenValueRule] = {}
    for attr_code, info in raw_open.items():
        acode = str(attr_code).strip()
        if not acode or not isinstance(info, Mapping):
            raise ValueError(f"Invalid open_attributes entry: {attr_code!r}")
        rx_raw = str(info.get("validation_regex") or "").strip()
        if not rx_raw:
            raise ValueError(f"Open attribute '{acode}' missing 'validation_regex'.")
        try:
            rx_compiled = re.compile(rx_raw)
        except re.error as exc:
            raise ValueError(f"Open attribute '{acode}' has invalid validation_regex {rx_raw!r}: {exc}") from exc
        out[acode] = OpenValueRule(
            attr_code=acode,
            eval_bucket=str(info.get("eval_bucket") or "A4").strip(),
            categories=tuple(str(c).strip() for c in (info.get("categories") or []) if str(c).strip()),
            evidence_policy=str(info.get("evidence_policy") or "text_or_structured_only").strip(),
            rule_refs=tuple(str(r).strip() for r in (info.get("rule_refs") or []) if str(r).strip()),
            validation_regex=rx_compiled,
            validation_regex_raw=rx_raw,
            required_units=tuple(str(u).strip() for u in (info.get("required_units") or []) if str(u).strip()),
            canonical_unit=str(info["canonical_unit"]).strip() if info.get("canonical_unit") else None,
            canonical_example=str(info.get("canonical_example") or "").strip(),
        )
    return out


def _pick_sentinel(text: str, *, preferred: str = DEFAULT_TM_SENTINEL) -> str:
    if preferred and preferred not in text:
        return preferred
    code = ord(preferred) if preferred else 0xE000
    while chr(code) in text:
        code += 1
    return chr(code)


def normalize_format(
    text: str | int | float | None,
    *,
    attr_code: str | None = None,
    preserve_standalone_tm_spaces: bool | None = None,
    config: NormalizationConfig | None = None,
) -> str:
    """Pure R9.1 format normalization aligned with `normalization_and_rules.json`.

    Order of operations:
    1. Strip zero-width characters (`_ZERO_WIDTH_RE`) and outer whitespace.
    2. BEFORE NFKC: replace `\\s*™\\s*` with a padded private sentinel (`U+E000` by default).
    3. Apply NFKC, remove `®`, lowercase, and translate via `punct_map` (including `×` -> `*`).
    4. Unless `preserve_standalone_tm_spaces` is True (default for `model_code`), replace
       standalone word-boundary `tm` (`(?<![a-z0-9])\\s*tm\\s*(?![a-z0-9])`) with the same sentinel.
    5. Collapse `\\s*<sentinel>\\s*` into `"tm"`.
    6. Strip whitespace around punctuation (`_AROUND_PUNCT_RE`) and collapse whitespace to single spaces.
    7. Strip whitespace between CJK (`\\u4e00-\\u9fff`) and ASCII alphanumerics or adjacent CJK,
       preserving single spaces between ASCII words (`New Wave` != `NewWave`).
    """
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""

    cfg = config or DEFAULT_NORMALIZATION_CONFIG

    s = _ZERO_WIDTH_RE.sub("", s).strip()
    if not s:
        return ""

    sentinel = _pick_sentinel(s, preferred=cfg.tm_sentinel)

    # Critical: protect explicit ™ BEFORE NFKC (NFKC turns ™ -> TM)
    s = _EXPLICIT_TM_RE.sub(f" {sentinel} ", s)

    s = unicodedata.normalize("NFKC", s).replace("®", "").lower().translate(cfg.punct_table)
    if cfg.trad_to_simp_table:
        s = s.translate(cfg.trad_to_simp_table)

    keep_tm_spaces = (
        (attr_code == "model_code")
        if preserve_standalone_tm_spaces is None
        else bool(preserve_standalone_tm_spaces)
    )
    if not keep_tm_spaces:
        s = _STANDALONE_TM_RE.sub(f" {sentinel} ", s)

    s = re.sub(rf"\s*{re.escape(sentinel)}\s*", "tm", s)
    s = _AROUND_PUNCT_RE.sub(r"\1", s)
    s = _WHITESPACE_RE.sub(" ", s).strip()
    s = _BETWEEN_ZH_EN_RE.sub("", s)
    s = _BETWEEN_ZH_RE.sub("", s)
    return s


# Initialize module-level defaults AFTER `normalize_format` is defined so test_vectors run at import.
DEFAULT_NORMALIZATION_CONFIG: NormalizationConfig = _build_normalization_config(
    rule_id=NORMALIZATION_VERSION,
    punct_map=DEFAULT_PUNCT_MAP,
    trad_to_simp_map=DEFAULT_TRAD_TO_SIMP_MAP,
    tm_sentinel=DEFAULT_TM_SENTINEL,
    test_vectors=DEFAULT_R91_TEST_VECTORS,
    raw_placeholders=DEFAULT_RAW_PLACEHOLDERS,
    verify_vectors=True,
)

DEFAULT_OPEN_VALUE_RULES: dict[str, OpenValueRule] = load_open_value_rules(
    {"open_attributes": DEFAULT_OPEN_VALUE_RULES_SPEC}
)


def detect_status_sentinel(
    value: object,
    *,
    config: NormalizationConfig | None = None,
) -> str | None:
    """Return `'MISSING'`, `'FAILED'`, or `None` for non-sentinel values."""
    if value is None:
        return "MISSING"
    if isinstance(value, list):
        return "MISSING" if len(value) == 0 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    if not isinstance(value, str):
        return None
    norm = normalize_format(value, config=config)
    if not norm or norm == "missing":
        return "MISSING"
    if norm == "failed":
        return "FAILED"
    return None


def canonical_decimal_str(raw: str) -> str | None:
    """Parse a strictly positive finite decimal and strip redundant trailing zeros."""
    try:
        d = Decimal(raw)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0:
        return None
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def _parse_multi_axis_measure(
    norm: str,
    *,
    allowed_units: Mapping[str, str],
    max_axes: int,
) -> str | None:
    """Parse 1..max_axes ordered numeric measurements requiring explicit valid units."""
    if not norm:
        return None
    parts = _AXIS_SPLIT_RE.split(norm)
    if not (1 <= len(parts) <= max_axes):
        return None

    nums: list[str] = []
    units: list[str | None] = []
    for part in parts:
        seg = part.strip()
        m = _AXIS_SEG_RE.match(seg)
        if not m:
            return None
        num_str = canonical_decimal_str(m.group(1))
        if num_str is None:
            return None
        raw_u = m.group(2)
        if raw_u:
            norm_u = allowed_units.get(raw_u)
            if norm_u is None:
                return None
            units.append(norm_u)
        else:
            units.append(None)
        nums.append(num_str)

    # Final axis MUST carry a valid unit (bare numbers rejected!)
    final_unit = units[-1]
    if final_unit is None:
        return None

    # Any earlier axis carrying a unit must agree with final_unit
    non_null_units = {u for u in units if u is not None}
    if len(non_null_units) > 1:
        return None

    return "*".join(nums) + final_unit


@dataclass(frozen=True, slots=True)
class OpenValueParseResult:
    ok: bool
    canonical_value: str | None = None
    canonical_key: str | None = None
    reason: str | None = None


def parse_open_value(
    attr_code: str,
    raw_value: str | int | float,
    *,
    key_prefix: str | None = None,
    norm_config: NormalizationConfig | None = None,
    open_rules: Mapping[str, OpenValueRule] | None = None,
) -> OpenValueParseResult:
    """Deterministically parse open-value attributes per `open_value_rules.json`.

    Supports all 10 open attributes (8 A4 hard parameters + `model_code` + `movement_model`).
    Validates against the rule's `validation_regex`, enforces required units and positive decimals,
    and returns a deterministic canonical value and canonical key (`open:<attr>:<canonical>`).
    """
    cfg = norm_config or DEFAULT_NORMALIZATION_CONFIG
    rules_map = open_rules if open_rules is not None else DEFAULT_OPEN_VALUE_RULES
    rule = rules_map.get(attr_code)
    if rule is None:
        return OpenValueParseResult(ok=False, reason=f"unsupported_open_value_attr:{attr_code}")

    prefix = f"open:{attr_code}:" if key_prefix is None else key_prefix
    norm = normalize_format(raw_value, attr_code=attr_code, config=cfg)
    if not norm or norm in cfg.placeholders:
        return OpenValueParseResult(ok=False, reason="invalid_or_placeholder_open_value")

    parsed: str | None = None

    if attr_code == "case_diameter_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=2,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_case_diameter_format_or_unit")

    elif attr_code == "case_thickness_mm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={"mm": "mm", "毫米": "mm"},
            max_axes=1,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_case_thickness_format_or_unit")

    elif attr_code == "water_resistance":
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        unit = {"m": "m", "米": "m", "atm": "atm", "bar": "bar"}.get(m.group(2))
        if num_str is None or unit is None:
            return OpenValueParseResult(ok=False, reason="invalid_water_resistance_format_or_unit")
        parsed = f"{num_str}{unit}"

    elif attr_code == "power_reserve":
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        m = _SINGLE_MEASURE_RE.match(norm)
        if not m:
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        num_str = canonical_decimal_str(m.group(1))
        # Per open_value_rules.json: hr/hrs/小时 -> h; preserve 日 / 天 granularity
        unit = {
            "h": "h",
            "hr": "h",
            "hrs": "h",
            "小时": "h",
            "日": "日",
            "天": "天",
        }.get(m.group(2))
        if num_str is None or unit is None:
            return OpenValueParseResult(ok=False, reason="invalid_power_reserve_format_or_unit")
        parsed = f"{num_str}{unit}"

    elif attr_code == "dimensions_cm":
        parsed = _parse_multi_axis_measure(
            norm,
            allowed_units={
                "cm": "cm",
                "厘米": "cm",
                "mm": "mm",
                "毫米": "mm",
                "寸": "寸",
                "英寸": "英寸",
            },
            max_axes=3,
        )
        if parsed is None or not rule.validation_regex.fullmatch(parsed):
            return OpenValueParseResult(ok=False, reason="invalid_dimensions_format_or_missing_unit")

    elif attr_code == "season_year":
        compact = norm.replace(" ", "")
        if not rule.validation_regex.fullmatch(compact):
            return OpenValueParseResult(ok=False, reason="invalid_season_year_format")
        m_y = _YEAR_RE.match(compact)
        if m_y:
            parsed = m_y.group(1)
        else:
            m_sw = _SEASON_YEAR_SUFFIX_SWAP_RE.match(compact)
            if m_sw:
                parsed = f"{m_sw.group(2)}{m_sw.group(1)}"
            else:
                parsed = compact

    elif attr_code == "season":
        compact = norm.replace(" ", "")
        if not rule.validation_regex.fullmatch(compact):
            return OpenValueParseResult(ok=False, reason="invalid_season_format")
        parsed = _CHINESE_SINGLE_SEASON_CANON.get(compact, compact)

    elif attr_code == "ring_or_size":
        cand = _RING_UNIT_SPACE_RE.sub("", norm)
        if not rule.validation_regex.fullmatch(cand):
            return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
        if cand in ("均码", "f"):
            parsed = "均码"
        else:
            m_rm = _RING_MEASURE_RE.match(cand)
            if not m_rm:
                return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
            num_str = canonical_decimal_str(m_rm.group(1))
            if num_str is None:
                return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
            raw_u = m_rm.group(2) or ""
            if raw_u in ("", "号", "码"):
                parsed = f"{num_str}号"
            else:
                len_map = {
                    "cm": "cm",
                    "厘米": "cm",
                    "mm": "mm",
                    "毫米": "mm",
                    "寸": "寸",
                    "英寸": "in",
                    "in": "in",
                }
                mapped_u = len_map.get(raw_u)
                if mapped_u is None:
                    return OpenValueParseResult(ok=False, reason="invalid_ring_or_size_format")
                parsed = f"{num_str}{mapped_u}"

    elif attr_code == "model_code":
        # Strip trailing isolated platform placeholder " F" (R3.3 / R4.4)
        cleaned = norm
        m_f = _MODEL_TRAILING_F_RE.match(cleaned)
        if m_f:
            cleaned = m_f.group(1).strip()
        if not cleaned or cleaned in cfg.placeholders:
            return OpenValueParseResult(ok=False, reason="invalid_model_code")
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_model_code")
        if not rule.validation_regex.fullmatch(cleaned):
            return OpenValueParseResult(ok=False, reason="invalid_model_code")
        parsed = cleaned

    elif attr_code == "movement_model":
        cleaned = _MOVEMENT_PREFIX_RE.sub("", norm).strip()
        if not cleaned or cleaned in cfg.placeholders:
            return OpenValueParseResult(ok=False, reason="invalid_movement_model")
        if re.fullmatch(r"0+(?:\.0+)?", cleaned):
            return OpenValueParseResult(ok=False, reason="zero_placeholder_movement_model")
        if not rule.validation_regex.fullmatch(cleaned):
            return OpenValueParseResult(ok=False, reason="invalid_movement_model")
        parsed = cleaned

    else:
        # Generic fallback for any future open attribute declared in open_value_rules.json
        if not rule.validation_regex.fullmatch(norm):
            return OpenValueParseResult(ok=False, reason=f"invalid_open_value:{attr_code}")
        parsed = norm

    return OpenValueParseResult(
        ok=True,
        canonical_value=parsed,
        canonical_key=f"{prefix}{parsed}",
    )


R63_GENERIC_SERIES_TERMS: frozenset[str] = frozenset(
    {
        "logo",
        "classic",
        "signature",
        "essentials",
    }
)

_SERIES_SYMBOL_CONNECTORS: frozenset[str] = frozenset(
    "&+×*/-–—−_·•・･'’‘~|@=:："
)

_SERIES_COLLAB_OR_PREP_RE = re.compile(
    r"^(?:"
    r"d['’]"
    r"|(?:x|vs\.?|feat\.?|ft\.?|collab|collaboration|and|et|with|avec"
    r"|de|du|des|di|da|del|della|degli|delle|by|for|of|in|on|at|to|from|par|pour|per|en|au|aux|sur|sous|à|von|van|der)"
    r"(?=$|\s|[\u4e00-\u9fff&+×*/\-–—−_·•・･'’‘~|@=:：])"
    r"|(?:联名|合作|跨界|与|和|及|之|的)"
    r")",
    re.IGNORECASE,
)


def _is_latin_alnum(ch: str) -> bool:
    if not ch:
        return False
    if ch.isascii():
        return ch.isalnum()
    return ch.isalpha() and "LATIN" in unicodedata.name(ch, "")


def _strip_trailing_series_and_category(
    value: str,
    *,
    sorted_category_terms: list[str],
    cat_norms: set[str],
    cfg: NormalizationConfig,
) -> str:
    out = value
    while True:
        prev = out
        if out.endswith("系列") and len(out) > 2:
            out = out[:-2].strip()
        for c in sorted_category_terms:
            c_low = c.lower()
            if len(out) > len(c) and out[len(out) - len(c) :].lower() == c_low:
                prefix = out[: -len(c)]
                if _is_latin_alnum(c_low[0]) and prefix and _is_latin_alnum(prefix[-1]):
                    continue
                rem = prefix.strip()
                if rem and normalize_format(rem, config=cfg) not in cat_norms:
                    out = rem
                    break
        if out.endswith("系列") and len(out) > 2:
            out = out[:-2].strip()
        if out == prev:
            break
    return out


def _matches_lexicon_series(
    text: str,
    *,
    lexicon: Any,
    own_brand_names: Iterable[str],
    category: str | None,
    brand_concept_id: str | None,
) -> bool:
    lookup_fn = getattr(lexicon, "lookup", None)
    if not callable(lookup_fn):
        return False

    if category is not None:
        cats_to_probe: list[str | None] = [category]
    else:
        cats_to_probe = [None]
        cat_attrs = getattr(lexicon, "category_attributes", None)
        if isinstance(cat_attrs, Mapping) and cat_attrs:
            for c in cat_attrs.keys():
                if c and c not in cats_to_probe:
                    cats_to_probe.append(c)
        else:
            concepts = getattr(lexicon, "concepts", None)
            if isinstance(concepts, Mapping):
                for entry in concepts.values():
                    for c in getattr(entry, "categories", ()) or ():
                        if c and c != "*" and c not in cats_to_probe:
                            cats_to_probe.append(c)

    brand_ids: list[str] = []
    if brand_concept_id is not None:
        brand_ids.append(brand_concept_id)
    else:
        for b in own_brand_names:
            for cat in cats_to_probe:
                bres = lookup_fn("brand", b, category=cat)
                if getattr(bres, "matched", False) and getattr(bres, "concept_id", None):
                    bid = str(bres.concept_id)
                    if bid not in brand_ids:
                        brand_ids.append(bid)
                    break

    probe_brands: list[str | None] = list(brand_ids) if brand_ids else [None]
    for bid in probe_brands:
        for cat in cats_to_probe:
            sres = lookup_fn("series", text, category=cat, brand_concept_id=bid)
            if getattr(sres, "matched", False) or (
                bid is None and getattr(sres, "reason", None) == "ambiguous_brand_required"
            ):
                return True
    return False


def clean_series_source_value(
    raw_series: str,
    *,
    own_brand_names: Iterable[str] = (),
    category_terms: Iterable[str] = (),
    protected_series_names: Iterable[str] = (),
    generic_series_terms: Iterable[str] | None = None,
    lexicon: Any | None = None,
    category: str | None = None,
    brand_concept_id: str | None = None,
    config: NormalizationConfig | None = None,
) -> str | None:
    """Public rule helper for cleaning raw source `series_name` fields (R6.1–R6.3).

    Order (aligned with conventions_v3 R6.2 & R6.3):
    1. Strip trailing `"-废弃"` / `"-重复"` tags and leading `"品类/"` slash prefix.
    2. Strip trailing generic category suffixes and `"系列"` suffix.
    3. Exact-match the stripped string against `protected_series_names` and (when
       provided) `lexicon` series concept canonical/synonym spellings; if matched,
       return directly without brand-prefix stripping.
    4. Strip leading own-brand name/alias at most once per R6.3 with all five
       safeguard classes enforced.

    Note: This is an extraction/annotation source-cleaning rule, NOT an automatic synonym
    expander for scoring predictions.
    """
    cfg = config or getattr(lexicon, "norm_config", None) or DEFAULT_NORMALIZATION_CONFIG
    text = str(raw_series or "").strip()
    if not text:
        return None
    text = unicodedata.normalize("NFKC", text).strip()

    # Step 1a: Strip trailing "-废弃" / "-重复" tags (R6.2)
    while True:
        prev = text
        for suffix in ("-废弃", "-重复"):
            if text.endswith(suffix):
                text = text[: -len(suffix)].strip()
        if text == prev:
            break
    if not text:
        return None

    sorted_cat_terms = sorted(
        {unicodedata.normalize("NFKC", str(x)).strip() for x in category_terms if str(x).strip()},
        key=len,
        reverse=True,
    )
    cat_norms = {normalize_format(c, config=cfg) for c in sorted_cat_terms if normalize_format(c, config=cfg)}
    protected_norms = {
        normalize_format(p, config=cfg) for p in protected_series_names if normalize_format(p, config=cfg)
    }
    raw_generic = R63_GENERIC_SERIES_TERMS if generic_series_terms is None else generic_series_terms
    generic_norms = {
        normalize_format(g, config=cfg) for g in raw_generic if normalize_format(g, config=cfg)
    }
    brand_candidates = sorted(
        {unicodedata.normalize("NFKC", str(b)).strip() for b in own_brand_names if str(b).strip()},
        key=len,
        reverse=True,
    )
    brand_norms = {normalize_format(b, config=cfg) for b in brand_candidates if normalize_format(b, config=cfg)}

    # Step 1b: Strip leading "品类/系列名" slash prefix (R6.2; preserves official slash names like 24/24)
    if "/" in text:
        left, right = text.split("/", 1)
        if normalize_format(left, config=cfg) in cat_norms and right.strip():
            text = right.strip()

    norm_step1 = normalize_format(text, config=cfg)
    if not norm_step1 or norm_step1 in cfg.placeholders:
        return None

    # Step 2: Strip trailing generic category terms and "系列" suffix (R6.2)
    text = _strip_trailing_series_and_category(
        text,
        sorted_category_terms=sorted_cat_terms,
        cat_norms=cat_norms,
        cfg=cfg,
    )
    norm_after_r62 = normalize_format(text, config=cfg)
    if not norm_after_r62 or norm_after_r62 in cfg.placeholders or norm_after_r62 in cat_norms:
        return None

    # Step 3: Exact-match stripped text against protected full official names and lexicon series
    # canonical/synonym spellings; if matched, return immediately without brand-prefix stripping
    if norm_after_r62 in protected_norms or (
        lexicon is not None
        and _matches_lexicon_series(
            text,
            lexicon=lexicon,
            own_brand_names=brand_candidates,
            category=category,
            brand_concept_id=brand_concept_id,
        )
    ):
        return text

    # Step 4: Strip leading own-brand name/alias at most ONCE when clearly separated and R6.3 safeguards allow
    for b in brand_candidates:
        b_low = b.lower()
        if len(text) < len(b) or text[: len(b)].lower() != b_low:
            continue
        rest = text[len(b) :]
        # Guard 1a: stripping leaves empty string -> do not strip, preserve original
        if not rest:
            break
        # Word-boundary guard: never slice inside a Latin word (Diorama, Diorever, DIORODEO, Guccissima)
        last_b = b_low[-1]
        first_r = rest[0].lower()
        if _is_latin_alnum(last_b) and _is_latin_alnum(first_r):
            continue

        rest_lws = rest.lstrip()
        # Guard 1b: whitespace-only remainder -> empty after strip
        if not rest_lws:
            break
        # Guard 4a: connected by symbol (&, +, ×, *, /, -, ·, ', etc.) -> preserve original
        if rest_lws[0] in _SERIES_SYMBOL_CONNECTORS:
            break
        # Guard 4b: connected by collaboration marker or preposition (x ..., de ..., d'..., by ..., etc.)
        if _SERIES_COLLAB_OR_PREP_RE.match(rest_lws):
            break

        candidate = rest_lws
        norm_cand = normalize_format(candidate, config=cfg)

        # Guard 1c: empty after stripping or only own brand name/alias remains (BVLGARI BVLGARI, GUCCI GUCCI)
        if not norm_cand or candidate == "系列" or norm_cand in brand_norms or norm_cand in cat_norms:
            break
        # Guard 2: only a single character remains (Tiffany T)
        alnum_cand = [ch for ch in norm_cand if ch.isalnum()]
        if len(candidate) <= 1 or len(norm_cand) <= 1 or len(alnum_cand) <= 1:
            break
        # Guard 3: only pure digits remain (Dior 8, Gucci 100, Tiffany 1837)
        if re.fullmatch(r"\d+", candidate) or re.fullmatch(r"\d+", norm_cand):
            break
        # Guard 5: only a generic series word remains (Logo, Classic, Signature, Essentials)
        if norm_cand in generic_norms:
            break

        text = candidate
        break

    norm_final = normalize_format(text, config=cfg)
    if not norm_final or norm_final in cfg.placeholders or norm_final in cat_norms:
        return None
    return text
