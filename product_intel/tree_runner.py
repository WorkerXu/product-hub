"""Recursive N-Level Routing Tree + Focused Single-Attribute WeMM-Ecom-2B Execution Engine.

Implements:
- Arbitrary N-level recursive tree traversal (max_depth=12 safety guard)
- Ancestor attribute disable & child attribute override handling
- Deterministic composite `scope_key` from sorted `scopeAttrCodes`
- Source-field dictionary fast-path (0 LLM calls)
- `standard_guided` mode: ZERO aliases in prompt (prefix-cache friendly), chunked by
  `maxGroupsPerCall` with bounded concurrency, strict 3-way MATCH/NONE/MISSING output,
  multi-chunk conflict tie-breaker, alias re-check before group creation, and
  anti-pollution auto-alias writeback with atomic `hit_count` tracking
- `exact_code` mode: extract -> normalize -> exact alias lookup / atomic group creation
  (NEVER fuzzy-merges distinct codes)
- `raw_only` mode: single-attribute extraction -> deterministic unit/composite parser
- Per-attribute on-demand VLM image supplement (`imagePolicy`), feeding visually
  extracted values into identical group/alias resolution and recursive tree drill-down
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from product_intel.extractor import _recover_numeric_unit_from_evidence, _should_trigger_image
from product_intel.image_prep import PreparedImage, prepare_images
from product_intel.model_client import ModelClient, ModelTruncationError
from product_intel.parsers import normalize_alias_key, parse_attribute_value
from product_intel.store import MAX_TREE_DEPTH, ProductIntelStore, legacy_grouping_mode_to_strategy

_PLACEHOLDER_TERMS: set[str] = {
    "无",
    "暂无",
    "未知",
    "不详",
    "不明",
    "没有",
    "空",
    "空白",
    "未提及",
    "未标注",
    "未提供",
    "未说明",
    "待定",
    "其他",
    "其它",
    "不限",
    "无明确",
    "未填写",
    "默认",
    "none",
    "null",
    "nil",
    "n/a",
    "na",
    "unknown",
    "other",
    "missing",
    "unspecified",
    "default",
    "-",
    "--",
    "---",
    "/",
    "—",
}

_SENTENCE_PUNCT_RE = re.compile(r"[。！？；!?\;\n\r]")
_HYPHEN_SPACE_RE = re.compile(r"[\s\-–—]+")
_META_LEAK_RE = re.compile(r"^(?:code|label|status|valueType|attr_code)\s*=", re.IGNORECASE)
_EVIDENCE_SPLIT_RE = re.compile(r"[\s,，、;；:：/|]+")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_DIGIT_RE = re.compile(r"\d")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_CODE_DIRTY_BRACKET_RE = re.compile(r"[()（）\[\]【】\"'“”‘’]")
_TRAILING_PAREN_RE = re.compile(r"\s*[\(（][^()（）]{1,40}[\)）]\s*$")
_TITLE_CODE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9._/-]{3,32}[A-Za-z0-9](?![A-Za-z0-9])")
_MEASUREMENT_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?(?:mm|cm|m|ml|g|kg|h|hr|atm|bar|v|w|hz|gb|tb|mah)$", re.IGNORECASE)


def _is_cross_script_pair(a: str, b: str) -> bool:
    """Return True when one term contains CJK characters and the other contains none."""
    a_cjk = bool(_CJK_CHAR_RE.search(a or ""))
    b_cjk = bool(_CJK_CHAR_RE.search(b or ""))
    return a_cjk != b_cjk


def _is_bilingual_slash_component(raw_term: str, target_term: str) -> bool:
    """Return True ONLY when `raw_term` is a cross-script bilingual slash wrapper containing
    `target_term` (e.g. 'ACME/星辰' -> '星辰'), never for same-script composite slash terms
    (e.g. 'A金属/B金属' or '碳/树脂') which represent distinct composite materials.
    """
    if "/" not in raw_term and "／" not in raw_term:
        return False
    target_k = normalize_alias_key(target_term)
    if not target_k:
        return False
    raw_parts = [p.strip() for p in re.split(r"[/／]", raw_term) if p.strip()]
    if len(raw_parts) < 2:
        return False
    matched_idx = [i for i, p in enumerate(raw_parts) if normalize_alias_key(p) == target_k]
    if not matched_idx:
        return False
    return any(
        _is_cross_script_pair(raw_parts[j], target_term)
        for j in range(len(raw_parts))
        if j not in matched_idx
    )


def _terms_share_root(a: str, b: str) -> bool:
    """Check whether two terms share at least one CJK character or digit (distinguishes
    granularity mismatches from unrelated cross-concept hallucinations).
    """
    a_cjk = set(_CJK_CHAR_RE.findall(a or ""))
    b_cjk = set(_CJK_CHAR_RE.findall(b or ""))
    if a_cjk and b_cjk and (a_cjk & b_cjk):
        return True
    a_digits = set(_DIGIT_RE.findall(a or ""))
    b_digits = set(_DIGIT_RE.findall(b or ""))
    if a_digits and b_digits and (a_digits & b_digits):
        return True
    return False


def _is_maskable_entity_span(span: str) -> bool:
    """Return True when a sibling entity value is long enough to mask safely without over-masking
    short generic tokens (>= 2 chars when CJK, >= 4 chars when pure ASCII).
    """
    s = str(span or "").strip()
    if not s or is_placeholder_value(s):
        return False
    return len(s) >= 2 if _CJK_CHAR_RE.search(s) else len(s) >= 4


def _expand_maskable_spans(val: str) -> list[str]:
    """Collect a full entity string plus any slash-delimited components that qualify for masking."""
    s = str(val or "").strip()
    out: list[str] = []
    if _is_maskable_entity_span(s):
        out.append(s)
    if "/" in s or "／" in s:
        for part in re.split(r"[/／]", s):
            p = part.strip()
            if _is_maskable_entity_span(p) and p not in out:
                out.append(p)
    return out


def _apply_parse_config_term_cleanup(
    term: str,
    attr: dict[str, Any],
    groups_out: dict[str, Any],
    attributes_out: dict[str, dict[str, Any]],
) -> str:
    """Deterministically clean extracted enum/text terms using optional `parseConfig` rules
    (`stripQuotes`, `stripParentAttrPrefix`, `stripPatterns`, `stripSuffixes`). Zero domain hardcoding.
    """
    cfg = attr.get("parseConfig") or {}
    if not isinstance(cfg, dict) or not term:
        return term
    s = str(term).strip()
    if cfg.get("stripQuotes"):
        s = s.strip("\"'“”‘’`").strip()

    if cfg.get("stripParentAttrPrefix"):
        parent_codes = list(attr.get("scopeAttrCodes") or [])
        legacy_sc = str((attr.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
        if legacy_sc and legacy_sc not in parent_codes:
            parent_codes.append(legacy_sc)
        prefix_cands: list[str] = []
        for pc in parent_codes:
            pgrp = groups_out.get(pc)
            if isinstance(pgrp, dict) and pgrp.get("canonicalName"):
                prefix_cands.append(str(pgrp["canonicalName"]).strip())
            pattr = attributes_out.get(pc) or {}
            for k in ("normalizedValue", "rawValue"):
                pv = pattr.get(k)
                if isinstance(pv, str) and pv.strip():
                    prefix_cands.append(pv.strip())
                    for part in re.split(r"[/／]", pv):
                        if part.strip():
                            prefix_cands.append(part.strip())
        # Longest prefix first so bilingual prefix strips before short prefix
        for pref in sorted({p for p in prefix_cands if len(p) >= 2}, key=len, reverse=True):
            if s.casefold().startswith(pref.casefold()) and len(s) > len(pref):
                rem = s[len(pref) :].lstrip(" -_/·:：")
                if not rem or is_placeholder_value(rem):
                    # Stripping the parent prefix left only a placeholder (e.g. "<brand>暂无") -> empty/missing!
                    return ""
                s = rem
                break

    raw_patterns = cfg.get("stripPatterns")
    if isinstance(raw_patterns, list):
        for pat in raw_patterns:
            pat_str = str(pat or "").strip()
            if not pat_str:
                continue
            try:
                rem = re.sub(pat_str, "", s).strip(" ,，、|｜/／-·")
            except re.error:
                continue
            if rem and not is_placeholder_value(rem):
                s = rem

    raw_suffixes = cfg.get("stripSuffixes")
    if isinstance(raw_suffixes, list):
        for suf in sorted((str(x).strip() for x in raw_suffixes if str(x).strip()), key=len, reverse=True):
            if s.endswith(suf) and len(s) > len(suf):
                rem = s[: -len(suf)].strip()
                if rem and not is_placeholder_value(rem):
                    s = rem
                    break

    return s or term


def _sanitize_exact_code_candidate(val: str, attr: dict[str, Any]) -> str:
    """Clean trailing parenthetical annotations or stray quotes on identifier codes."""
    s = str(val or "").strip().strip("\"'“”‘’")
    if not s:
        return ""
    if str(attr.get("valueType") or "").strip().lower() == "identifier":
        stripped = _TRAILING_PAREN_RE.sub("", s).strip()
        if stripped and _DIGIT_RE.search(stripped):
            s = stripped
    return s


def _is_clean_exact_code(val: str, attr: dict[str, Any]) -> bool:
    """Validate whether a candidate `exact_code` value is clean (respecting `regexPattern` and
    enforcing alphanumeric-no-CJK hygiene when `valueType == 'identifier'`).
    """
    s = str(val or "").strip()
    if not s or is_placeholder_value(s):
        return False
    parse_cfg = attr.get("parseConfig") or {}
    regex_pat = str(parse_cfg.get("regexPattern") or "").strip()
    if regex_pat:
        try:
            if not re.fullmatch(regex_pat, s):
                return False
        except re.error:
            pass
    val_type = str(attr.get("valueType") or "").strip().lower()
    if val_type == "identifier" or bool(parse_cfg.get("alphanumericOnly")):
        if len(s) < 2 or len(s) > 48:
            return False
        if not _DIGIT_RE.search(s):
            return False
        if _CJK_CHAR_RE.search(s):
            return False
        if _CODE_DIRTY_BRACKET_RE.search(s):
            return False
    return True


def _has_title_identifier_conflict(source_val: str, raw_item: dict[str, Any] | None) -> bool:
    """Detect when a catalog identifier field disagrees with an explicit alphanumeric identifier
    present in the product title (common in unmapped/stale upstream SKU mappings).
    """
    if not isinstance(raw_item, dict):
        return False
    title = str(raw_item.get("title") or raw_item.get("sku_name") or "").strip()
    if not title:
        return False
    src_k = normalize_alias_key(source_val, strip_punctuation=True)
    title_k = normalize_alias_key(title, strip_punctuation=True)
    if not src_k or src_k in title_k:
        return False
    # Look for a genuine alphanumeric identifier token in title (both letter & digit, len >= 5, not a unit measurement)
    for tok in _TITLE_CODE_TOKEN_RE.findall(title):
        if _MEASUREMENT_TOKEN_RE.match(tok):
            continue
        if _ASCII_LETTER_RE.search(tok) and _DIGIT_RE.search(tok) and len(tok) >= 5:
            return True
    return False


def _filter_raw_only_multivalue(vals: list[Any], attr: dict[str, Any]) -> list[str]:
    """Filter multi-value source lists using optional `parseConfig` hygiene rules
    (`splitDelimiters`, `splitWhitespace`, `maxItemLength`, `excludeSentencePunctuation`).
    """
    cfg = attr.get("parseConfig") or {}
    max_len = int(cfg.get("maxItemLength") or 0)
    excl_sent = bool(cfg.get("excludeSentencePunctuation", False))
    split_ws = bool(cfg.get("splitWhitespace", False))
    raw_delims = str(cfg.get("splitDelimiters") or "")
    delim_re = re.compile(f"[{re.escape(raw_delims)}]+") if raw_delims else None
    cleaned: list[str] = []
    for item in vals:
        s = str(item or "").strip()
        if not s or is_placeholder_value(s):
            continue
        chunks = delim_re.split(s) if delim_re is not None else [s]
        parts: list[str] = []
        for ch in chunks:
            c_str = ch.strip()
            if not c_str:
                continue
            if split_ws and " " in c_str:
                parts.extend(c_str.split())
            else:
                parts.append(c_str)
        for p in parts:
            p_clean = p.strip()
            if not p_clean or is_placeholder_value(p_clean):
                continue
            if excl_sent and _SENTENCE_PUNCT_RE.search(p_clean):
                continue
            if max_len > 0 and len(p_clean) > max_len:
                continue
            if p_clean not in cleaned:
                cleaned.append(p_clean)
    return cleaned


_UNKNOWN_VISUAL_OBS_TOKENS: tuple[str, ...] = (
    "无法判断",
    "无法确认",
    "无法辨认",
    "不确定",
    "其他或无法",
    "其他/无法",
)


def _is_unknown_visual_observation(val: str) -> bool:
    s = str(val or "").strip().lower()
    if not s or s in ("other", "unknown", "uncertain", "其他", "其它", "未知"):
        return True
    return any(tok in s for tok in _UNKNOWN_VISUAL_OBS_TOKENS)


def _has_deterministic_evidence_negation(evidence: str, value: str) -> bool:
    """Zero-cost deterministic guard catching explicit self-contradictions where the VLM's own
    evidence explicitly negates the mapped value (e.g. '非皮革' while mapped value is '皮革').
    """
    ev = str(evidence or "").strip().lower()
    val = str(value or "").strip().lower()
    if not ev or not val or len(val) < 2:
        return False
    neg_patterns = (f"非{val}", f"不是{val}", f"并非{val}", f"不属于{val}", f"无{val}")
    return any(p in ev for p in neg_patterns)


def _evaluate_visual_rules(
    observations: dict[str, Any],
    rules: list[dict[str, Any]],
    default_value: str | None = None,
) -> str | None:
    """Deterministically map structured VLM observations to a canonical value via declarative rules.

    Any open-exit unknown/other observation immediately yields `default_value` (typically None -> missing).
    """
    if not isinstance(observations, dict):
        return default_value
    norm_obs: dict[str, str] = {}
    for k, v in observations.items():
        if isinstance(v, list):
            v = next((x for x in v if x is not None and str(x).strip()), None)
        if v is not None and str(v).strip():
            s = str(v).strip()
            if _is_unknown_visual_observation(s):
                return default_value
            norm_obs[str(k).strip()] = s
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        when = rule.get("when")
        val = rule.get("value")
        if not isinstance(when, dict) or not val:
            continue
        matched = True
        for k, allowed in when.items():
            obs_val = norm_obs.get(str(k).strip())
            if isinstance(allowed, list):
                if obs_val not in [str(x).strip() for x in allowed]:
                    matched = False
                    break
            elif obs_val != str(allowed).strip():
                matched = False
                break
        if matched:
            return str(val).strip()
    return default_value


def is_alphanumeric_code_to_cjk_hallucination(raw_term: str, norm_term: str, user_input_text: str) -> bool:
    """Detect when a pure alphanumeric model/SKU code (0 CJK chars, contains digits) is
    hallucinated into an unrelated digitless CJK taxonomy word not present in the input text.
    """
    raw_k = normalize_alias_key(raw_term, strip_punctuation=True)
    norm_k = normalize_alias_key(norm_term, strip_punctuation=True)
    if not raw_k or not norm_k or raw_k == norm_k:
        return False
    if norm_k in normalize_alias_key(user_input_text, strip_punctuation=True):
        return False
    raw_cjk = _CJK_CHAR_RE.findall(raw_term)
    norm_cjk = _CJK_CHAR_RE.findall(norm_term)
    return bool((not raw_cjk) and norm_cjk and _DIGIT_RE.search(raw_term) and not _DIGIT_RE.search(norm_term))


def is_cjk_rewrite_plausible(raw_term: str, norm_term: str, user_input_text: str) -> bool:
    """Guard against a 2B model hallucinating an unrelated rewrite in Stage 1
    (e.g. rewriting an alphanumeric identifier into an unrelated digitless CJK taxonomy word,
    or rewriting one CJK entity into an unrelated one with zero character overlap).

    Allows:
    - Identical strings
    - Any normalized term explicitly present in user_input_text
    - Pure-alpha cross-script translations (which are further verified by Pairwise Gate)
    - CJK synonym normalizations sharing >= 40% CJK character overlap
    """
    raw_k = normalize_alias_key(raw_term, strip_punctuation=True)
    norm_k = normalize_alias_key(norm_term, strip_punctuation=True)
    if not raw_k or not norm_k or raw_k == norm_k:
        return True
    if norm_k in normalize_alias_key(user_input_text, strip_punctuation=True):
        return True
    if is_alphanumeric_code_to_cjk_hallucination(raw_term, norm_term, user_input_text):
        return False
    raw_cjk = set(_CJK_CHAR_RE.findall(raw_term))
    norm_cjk = set(_CJK_CHAR_RE.findall(norm_term))
    if not raw_cjk or not norm_cjk:
        # Cross-script translation (ASCII <-> CJK); semantic equivalence checked by Pairwise Gate
        return True
    overlap = len(raw_cjk & norm_cjk) / max(1, min(len(raw_cjk), len(norm_cjk)))
    return overlap >= 0.4


def is_placeholder_value(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    if not s:
        return True
    if _META_LEAK_RE.match(s):
        return True
    norm = normalize_alias_key(s)
    return not norm or norm in _PLACEHOLDER_TERMS


def is_evidence_grounded_in_text(evidence: str | None, text: str) -> bool:
    """Verify an extracted evidence snippet is genuinely grounded in the input product text.

    Guards against 2B models copying candidate standard terms or world-knowledge defaults
    when the product text never mentioned the attribute.
    """
    if is_placeholder_value(evidence):
        return False
    txt_clean = normalize_alias_key(text, strip_punctuation=True)
    if not txt_clean:
        return False
    ev_str = str(evidence or "").strip()
    ev_clean = normalize_alias_key(ev_str, strip_punctuation=True)
    if not ev_clean:
        return False
    if ev_clean in txt_clean:
        return True
    # Check meaningful sub-segments (e.g. "key: value" -> "value" present in text)
    for seg in _EVIDENCE_SPLIT_RE.split(ev_str):
        seg_clean = normalize_alias_key(seg, strip_punctuation=True)
        if not seg_clean or seg_clean in _PLACEHOLDER_TERMS:
            continue
        if len(seg_clean) >= 2 and seg_clean in txt_clean:
            return True
        if len(seg_clean) == 1 and "\u4e00" <= seg_clean <= "\u9fff" and seg_clean in txt_clean:
            return True
    # Fallback: contiguous 2-char bigram overlap >= 50%
    if len(ev_clean) >= 2:
        bigrams = [ev_clean[i : i + 2] for i in range(len(ev_clean) - 1)]
        hits = sum(1 for bg in bigrams if bg in txt_clean)
        if hits / len(bigrams) >= 0.5:
            return True
    return False


def is_clean_auto_alias(term: str | None, *, confidence: float, max_len: int) -> bool:
    """Anti-pollution guard for automatic alias writeback."""
    if confidence < 0.75:
        return False
    if not term:
        return False
    clean = str(term).strip()
    if not clean:
        return False
    if len(clean) < 1 or len(clean) > max(1, int(max_len)):
        return False
    if _SENTENCE_PUNCT_RE.search(clean):
        return False
    if is_placeholder_value(clean):
        return False
    return True


def compute_composite_scope_key(
    attr: dict[str, Any],
    groups_out: dict[str, Any],
    attributes_out: dict[str, dict[str, Any]],
) -> str:
    """Compute deterministic composite scope_key from sorted `scopeAttrCodes`."""
    raw_codes = list(attr.get("scopeAttrCodes") or [])
    if not raw_codes:
        legacy_scope = str((attr.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
        if legacy_scope:
            raw_codes = [legacy_scope]
    sorted_codes = sorted({str(c).strip() for c in raw_codes if str(c).strip()})
    if not sorted_codes:
        return ""

    parts: list[str] = []
    for sc in sorted_codes:
        parent_grp = groups_out.get(sc)
        if isinstance(parent_grp, dict) and parent_grp.get("groupCode"):
            parts.append(f"{sc}:{parent_grp['groupCode']}")
        elif (
            isinstance(parent_grp, list)
            and parent_grp
            and isinstance(parent_grp[0], dict)
            and parent_grp[0].get("groupCode")
        ):
            parts.append(f"{sc}:{parent_grp[0]['groupCode']}")
        else:
            parent_ext = attributes_out.get(sc) or {}
            parent_norm = parent_ext.get("normalizedValue")
            if isinstance(parent_norm, str) and parent_norm.strip():
                parts.append(f"{sc}:raw:{normalize_alias_key(parent_norm)}")
            else:
                parts.append(f"{sc}:__unscoped__")
    return "|".join(parts)


def _topo_sort_node_attributes(attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order enabled attributes by sortOrder while ensuring sibling scope dependencies run first."""
    base_sorted = sorted(attrs, key=lambda a: (int(a.get("sortOrder", 0)), str(a.get("code", ""))))
    by_code = {a["code"]: a for a in base_sorted}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[dict[str, Any]] = []

    def _visit(code: str) -> None:
        if code in visited or code in visiting:
            return
        attr = by_code.get(code)
        if attr is None:
            return
        visiting.add(code)
        deps = list(attr.get("scopeAttrCodes") or [])
        legacy = str((attr.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
        if legacy and legacy not in deps:
            deps.append(legacy)
        for da in ((attr.get("parseConfig") or {}).get("distinctFromAttrs") or []):
            ds = str(da or "").strip()
            if ds and ds not in deps:
                deps.append(ds)
        for dep in deps:
            if dep and dep in by_code and dep != code:
                _visit(dep)
        visiting.discard(code)
        visited.add(code)
        ordered.append(attr)

    for a in base_sorted:
        _visit(a["code"])
    return ordered


def _extract_source_field_value(
    raw_item: dict[str, Any] | None,
    source_field_hints: list[str],
) -> tuple[str | None, Any]:
    """Return `(matched_field_name, raw_value)` for the first non-empty hint present in `raw_item`."""
    if not isinstance(raw_item, dict) or not source_field_hints:
        return None, None
    for field in source_field_hints:
        key = str(field or "").strip()
        if not key:
            continue
        val: Any = None
        if key in raw_item:
            val = raw_item[key]
        elif "." in key:
            cur: Any = raw_item
            for part in key.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    cur = None
                    break
            val = cur
        if val is None:
            continue
        if isinstance(val, str):
            clean = val.strip()
            if clean and not is_placeholder_value(clean):
                return key, clean
        elif isinstance(val, list):
            non_empty = [v for v in val if v is not None and not is_placeholder_value(v)]
            if non_empty:
                return key, non_empty
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            return key, str(val)
    return None, None


def _get_attr_strategy(attr: dict[str, Any]) -> str:
    s = str(attr.get("extractionStrategy") or "").strip().lower()
    if s in ("standard_guided", "exact_code", "raw_only"):
        return s
    return legacy_grouping_mode_to_strategy(attr.get("groupingMode"), str(attr.get("valueType") or "text"))


def _get_new_group_status(attr: dict[str, Any]) -> str:
    gcfg = attr.get("groupingConfig") or {}
    return "pending" if str(gcfg.get("newGroupStatus") or "active").strip().lower() == "pending" else "active"


def _get_model_tier(attr: dict[str, Any]) -> str:
    gcfg = attr.get("groupingConfig") or {}
    pcfg = attr.get("parseConfig") or {}
    tier = str(gcfg.get("modelTier") or pcfg.get("modelTier") or "default").strip().lower()
    return "advanced" if tier == "advanced" else "default"


# ---------------------------------------------------------------------------
# Prefix-Cache Friendly Single-Attribute Prompts (ZERO Aliases in Prompt!)
# ---------------------------------------------------------------------------


def build_standard_guided_extract_prompt(attr: dict[str, Any]) -> str:
    """Stage 1 focused extraction prompt (ZERO candidate list -> zero anchoring/hallucination bias)."""
    lines = [
        "你是精准的电商商品单属性抽取引擎。",
        f"目标属性：{attr['label']}",
    ]
    if attr.get("description"):
        lines.append(f"属性说明：{attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"抽取与规范指引：{attr['extractionHint']}")
    lines.extend(
        [
            "",
            "严格要求：",
            f"1. 先在 reason 中核查【商品信息】原文是否明确提及目标属性【{attr['label']}】；严禁凭常识猜测，也严禁把其他属性（如颜色、品牌、型号、材质等）张冠李戴。",
            "2. 若原文未明确提及目标属性，返回 found=false、evidence=null、rawTerm=null、normalizedTerm=null、confidence=0.0。严禁输出“无/未知/暂无/其他/默认/none”等占位词。",
            "3. 若原文明确提及：先将证明该属性的原文精确片段原样摘录到 evidence，再提取原文中表示该属性本身的简洁原子词到 rawTerm（严禁填入商品标题、无关品牌/系列或无关材质词），最后按上方指引给出简洁规范词到 normalizedTerm。",
            '按字段顺序输出严格 JSON（reason 限 25 字内）：{"reason": "...", "found": true|false, "evidence": string|null, "rawTerm": string|null, "normalizedTerm": string|null, "confidence": 0.0-1.0}',
        ]
    )
    return "\n".join(lines)


def build_standard_guided_match_prompt(
    attr: dict[str, Any],
    canonical_names: list[str],
    *,
    is_tiebreaker: bool = False,
) -> str:
    """Stage 2 canonical-only synonym alignment prompt (ZERO aliases in prompt, prefix-cache friendly)."""
    header = (
        f"你是严格的电商商品属性标准词裁决引擎，当前属性：【{attr['label']}】。"
        "请从下方候选标准词中选出最多一个与待归组词完全等价的标准词；若都不等价则判 false。"
        if is_tiebreaker
        else f"你是严格的电商商品属性标准词同义判定引擎，当前属性：【{attr['label']}】。"
    )
    lines = [header]
    if attr.get("description"):
        lines.append(f"属性说明：{attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"业务规则：{attr['extractionHint']}")
    lines.extend(
        [
            "判定准则：",
            "1. 仅当【待归组词】与某个【候选标准词】指代完全同一实体/完全同一概念（同义词、中英文等价、拼写变体，或上方业务规则明确写明等价关系）时，才判 isExactSynonym=true。",
            "2. 严禁将不同实体、不同品牌/不同名称（若均为中文专名且字面不同，哪怕仅一字之差、读音相近或共享单个汉字也绝对不可合并）、子母品牌、不同颜色、不同材质、不同子系列（含额外限定词如“女装X”与“X”）、或上下位大类与具体细分品种（如具体材质品种与笼统大类）判为同义！",
            f"候选标准词列表：{json.dumps(canonical_names, ensure_ascii=False)}",
            '按字段顺序输出严格 JSON（reason 限 30 字内）：{"reason": "...", "isExactSynonym": true|false, "matchedCanonical": "仅true时原样复制命中的候选标准词，否则null", "confidence": 0.0-1.0}',
        ]
    )
    return "\n".join(lines)


def build_standard_guided_pair_verify_prompt(attr: dict[str, Any]) -> str:
    """Focused pairwise equivalence verification prompt (100% domain-agnostic, ZERO aliases).

    Uses a strict 1->2->3 rule order so explicit business rules cleanly govern allowed normalizations
    while hard bans prevent false entity/sub-series/hypernym merges without Thinking loops.
    """
    lines = [
        f"你是电商属性【{attr['label']}】的同义词二元复核引擎。",
    ]
    if attr.get("description"):
        lines.append(f"属性说明：{attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"归组规则：{attr['extractionHint']}")
    lines.extend(
        [
            "",
            "请严格按 1→2→3 顺序判定：",
            "1. 【先查禁止项】若值A与值B触犯上方【归组规则】明确列出的“禁止合并”条件，或分属不同品牌/系列/子系列（一方比另一方多出独立子系列或版本限定后缀），或属于未声明归并的上下位包含关系（具体细分品种与笼统大类），直接输出 same=false。",
            "2. 【再查允许项】在不触犯第1条的前提下，若值A与值B符合上方【归组规则】明确列出的“允许归并”条件（含等价转换、同一品牌/实体的完整中英文对照/官方简称/简繁变体，或去除规定修饰词后核心相同），输出 same=true。",
            "3. 【默认拒绝】其余未声明归并的不同材质、不同颜色、不同结构等不同表达一律输出 same=false。",
            '按字段顺序输出严格 JSON（reason 限 30 字内，禁止使用双引号）：{"reason": "...", "same": true或false}',
        ]
    )
    return "\n".join(lines)


def _parse_pair_verify_response(parsed_json: Any) -> dict[str, Any]:
    obj = parsed_json if isinstance(parsed_json, dict) else {}
    same_val = obj.get("same")
    if isinstance(same_val, bool):
        same = same_val
    elif isinstance(same_val, str):
        same = same_val.strip().lower() in ("true", "yes", "1")
    else:
        same = False
    reason = str(obj.get("reason") or "").strip()
    return {"same": same, "reason": reason}


def build_standard_guided_system_prompt(
    attr: dict[str, Any],
    canonical_names: list[str],
    *,
    is_tiebreaker: bool = False,
) -> str:
    """Backwards-compatible alias for Stage 2 canonical-only matching prompt."""
    return build_standard_guided_match_prompt(attr, canonical_names, is_tiebreaker=is_tiebreaker)


def build_exact_code_system_prompt(attr: dict[str, Any]) -> str:
    val_type = str(attr.get("valueType") or "identifier").strip().lower()
    cross_check_title = bool((attr.get("parseConfig") or {}).get("crossCheckTitle", False))
    lines = [
        "你是精准的电商商品型号/编号/标识码抽取引擎。",
        f"目标属性：{attr['label']}",
    ]
    if attr.get("description"):
        lines.append(f"属性说明：{attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"抽取指引：{attr['extractionHint']}")
    rules = [
        "",
        "严格要求：",
        f"1. 仅抽取【商品信息】原文中明确属于【{attr['label']}】的原样核心编码，严禁臆造、猜测，严禁把其他属性（如其他编号、颜色、尺寸、材质、中文修饰语或括号备注）张冠李戴。",
    ]
    if val_type == "identifier":
        if cross_check_title:
            rules.append("2. 标识码类属性只保留纯字母/数字/连字符/点号/斜杠组成的编号主体（去除任何中文后缀、引号与括号说明）；若标题中的明确编号与脏目录字段冲突，优先提取标题中的纯净编号；若原文无含数字的有效编号则返回 MISSING。")
        else:
            rules.append(f"2. 标识码类属性只保留纯字母/数字/连字符/点号/斜杠组成的编号主体（去除任何中文后缀、引号与括号说明）；若原文未明确标注属于【{attr['label']}】的独立编号，必须直接返回 MISSING。")
    else:
        rules.append("2. 保持原样简洁输出，去除无关前后缀修饰。")
    rules.extend(
        [
            '3. 若原文未提及有效编码，返回 {"evidence": null, "status": "MISSING", "code": null, "confidence": 0.0}。',
            '按字段顺序输出严格 JSON：{"evidence": "原文精确片段或null", "status": "OK"|"MISSING", "code": string|null, "confidence": 0.0-1.0}',
        ]
    )
    lines.extend(rules)
    return "\n".join(lines)


def build_raw_only_system_prompt(attr: dict[str, Any]) -> str:
    val_type = str(attr.get("valueType") or "text").strip().lower()
    is_multi = bool(attr.get("multiValue"))
    lines = [
        "你是精准的电商商品单属性数值/文本抽取引擎。",
        f"目标属性：{attr['label']}（值类型：{val_type}）",
    ]
    if attr.get("description"):
        lines.append(f"属性说明：{attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"抽取指引：{attr['extractionHint']}")
    parse_cfg = attr.get("parseConfig") or {}
    if parse_cfg:
        lines.append(f"解析配置：{json.dumps(parse_cfg, ensure_ascii=False, sort_keys=True)}")
    rules = [
        "",
        "严格要求：",
        f"1. 先在 reason 中核查【商品信息】原文是否明确提及目标属性【{attr['label']}】；严禁凭常识猜测或把其他无关属性张冠李戴。",
    ]
    if val_type == "numeric":
        rules.append("2. 数值型属性必须完整保留原文数值与原始单位（如 \"40mm\"、\"4.0cm\"、\"7.5毫米\"），不要丢弃单位。")
    elif val_type == "composite":
        rules.append("2. 复合属性请输出原文完整尺寸短语或按子字段键构成的对象。")
    elif is_multi:
        rules.append("2. 多值属性以字符串数组输出；仅保留原文明确属于目标属性的项。")
    else:
        rules.append("2. 仅提取原文明确属于目标属性的简洁内容。")
    rules.extend(
        [
            '3. 若原文未明确提及目标属性，必须返回 {"reason": "原文未提及", "status": "MISSING", "evidence": null, "rawValue": null, "confidence": 0.0}。',
            '按字段顺序输出严格 JSON（reason 限 25 字内）：{"reason": "...", "status": "OK"|"MISSING"|"AMBIGUOUS", "evidence": "原文精确片段或null", "rawValue": <string|number|object|array|null>, "confidence": 0.0-1.0}',
        ]
    )
    lines.extend(rules)
    return "\n".join(lines)


def build_single_attr_image_system_prompt(attr: dict[str, Any]) -> str:
    img_cfg = attr.get("imageConfig") or {}
    visual_schema = img_cfg.get("visualSchema")
    lines = [
        "你是精准的多模态电商商品视觉单属性补抽引擎。",
        "核心反幻觉原则：只报告图片中清晰可见的特征或清晰可读的文字；若图片空白、看不清、商品不存在该部位或无法确认，必须返回 status=\"missing\"，严禁臆测。",
        f"目标属性：{attr['label']}（值类型：{attr.get('valueType', 'text')}）",
    ]
    if img_cfg.get("visualHint"):
        lines.append(f"视觉观察指引：{img_cfg['visualHint']}")
    elif attr.get("extractionHint"):
        lines.append(f"属性规范：{attr['extractionHint']}")
    if img_cfg.get("requiresOcr"):
        lines.append("OCR 要求：准确读取图片中印刷或雕刻的品牌标识/编码文字，模糊不清则留空。")
    if isinstance(visual_schema, list) and visual_schema:
        lines.append("请严格依据画面客观事实填写以下视觉特征（每项必须原样复制对应选项之一，且必须与 evidence 描述一致；若画面特征不属于任何明确类别或无法确认，请选择“其他/无法确认/无法判断”选项或直接返回 status=\"missing\"，严禁强行归类）：")
        for field in visual_schema:
            if not isinstance(field, dict):
                continue
            fkey = str(field.get("key") or "").strip()
            flabel = str(field.get("label") or fkey).strip()
            opts = field.get("options") or []
            if fkey and isinstance(opts, list) and opts:
                lines.append(f"- {fkey}（{flabel}）：{json.dumps(opts, ensure_ascii=False)}")
        lines.append(
            '按字段顺序输出严格 JSON：{"evidence": "简洁客观描述画面所见", "status": "ok"|"missing"|"ambiguous", "observations": {<按上述key填写，仅status=ok时非null>}, "imageIndex": <从0开始的整数>, "confidence": 0.0-1.0}'
        )
    else:
        lines.append("严格一致性：rawValue 必须与 evidence 中观察到的视觉事实完全一致，绝不允许自相矛盾。")
        lines.append(
            '按字段顺序输出严格 JSON：{"evidence": "简洁描述画面依据", "rawValue": <简洁规范值或null>, "imageIndex": <从0开始的整数>, "confidence": 0.0-1.0, "status": "ok"|"missing"|"ambiguous"}'
        )
    return "\n".join(lines)


def build_vlm_evidence_consistency_prompt(attr: dict[str, Any]) -> str:
    """Universal text-only VLM evidence-observation-value consistency verification prompt (100% domain-agnostic)."""
    img_cfg = attr.get("imageConfig") or {}
    lines = [
        "你是严格的电商视觉抽取证据一致性校验引擎。",
        f"目标属性：{attr['label']}",
    ]
    if img_cfg.get("visualHint"):
        lines.append(f"视觉判断规则：{img_cfg['visualHint']}")
    lines.extend(
        [
            "",
            "请逐项核对【画面描述（evidence）】、【结构化观测（observations，若有）】与最终【候选值（value）】三者是否严格一致、无任何颜色/材质/形态矛盾，且符合视觉判断规则：",
            "必须判 consistent=false 的情况：",
            "1. evidence 描述的颜色、材质、纹理或形态与 observations 中任一字段或 value 存在矛盾（例如 evidence 描述一种颜色/材质而 observations 颜色/材质字段或 value 输出另一种；或 evidence 含明确否定词如“非X/不是X/无X”）。",
            "2. evidence 描述了规则要求留空/拒判的情形（例如特殊材质无法辨别底材成分、模糊/遮挡/不确定等），却强行输出了具体分类值。",
            "3. evidence 根本未提供支持 value 的视觉依据。",
            "仅当 evidence、observations 与 value 三者客观、直接、无矛盾一致时判 consistent=true。",
            '按字段顺序输出严格 JSON（reason 限 35 字内，禁止使用双引号）：{"reason": "...", "consistent": true或false}',
        ]
    )
    return "\n".join(lines)


def _parse_standard_guided_extract_response(parsed_json: Any) -> dict[str, Any]:
    """Parse Stage 1 extraction JSON (supporting both new `found/rawTerm/normalizedTerm` and legacy formats)."""
    obj = parsed_json if isinstance(parsed_json, dict) else {}
    has_evidence_key = "evidence" in obj
    evidence = str(obj.get("evidence") or "").strip() if obj.get("evidence") is not None else ""

    # New Stage 1 schema: {"found": bool, "evidence": ..., "rawTerm": ..., "normalizedTerm": ..., "confidence": ...}
    if "found" in obj or "rawTerm" in obj or "normalizedTerm" in obj:
        found = bool(obj.get("found", False))
        raw_term = str(obj.get("rawTerm") or "").strip() or None
        norm_term = str(obj.get("normalizedTerm") or "").strip() or None
        if not raw_term and norm_term:
            raw_term = norm_term
        if not norm_term and raw_term:
            norm_term = raw_term
        if not found or (is_placeholder_value(raw_term) and is_placeholder_value(norm_term)):
            return {
                "found": False,
                "hasEvidenceKey": has_evidence_key,
                "evidence": "",
                "rawTerm": None,
                "normalizedTerm": None,
                "confidence": 0.0,
            }
        if is_placeholder_value(raw_term):
            raw_term = norm_term
        if is_placeholder_value(norm_term):
            norm_term = raw_term
        try:
            conf = float(obj.get("confidence", 0.92))
        except (TypeError, ValueError):
            conf = 0.92
        return {
            "found": True,
            "hasEvidenceKey": has_evidence_key,
            "evidence": evidence,
            "rawTerm": raw_term,
            "normalizedTerm": norm_term,
            "confidence": round(max(0.0, min(1.0, conf)), 4),
        }

    # Legacy single-call format fallback (e.g. mock responses in unit tests)
    legacy = _parse_standard_guided_response(obj)
    if legacy["status"] == "MISSING":
        return {
            "found": False,
            "hasEvidenceKey": has_evidence_key,
            "evidence": "",
            "rawTerm": None,
            "normalizedTerm": None,
            "confidence": 0.0,
        }
    raw_t = legacy["term"] or legacy["matchedCanonical"] or legacy["suggestedCanonical"]
    norm_t = legacy["suggestedCanonical"] or legacy["matchedCanonical"] or legacy["term"]
    if is_placeholder_value(raw_t) and is_placeholder_value(norm_t):
        return {
            "found": False,
            "hasEvidenceKey": has_evidence_key,
            "evidence": "",
            "rawTerm": None,
            "normalizedTerm": None,
            "confidence": 0.0,
        }
    if is_placeholder_value(raw_t):
        raw_t = norm_t
    if is_placeholder_value(norm_t):
        norm_t = raw_t
    return {
        "found": True,
        "hasEvidenceKey": has_evidence_key,
        "evidence": evidence,
        "rawTerm": raw_t,
        "normalizedTerm": norm_t,
        "confidence": legacy["confidence"],
        "legacyMatchedCanonical": legacy["matchedCanonical"] if legacy["status"] == "MATCH" else None,
    }


def _parse_standard_guided_match_response(parsed_json: Any) -> dict[str, Any]:
    """Parse Stage 2 synonym alignment JSON (supporting both new `isExactSynonym` and legacy `status` formats)."""
    obj = parsed_json if isinstance(parsed_json, dict) else {}
    if "isExactSynonym" in obj:
        is_syn = bool(obj.get("isExactSynonym"))
        mc = str(obj.get("matchedCanonical") or "").strip() or None
        reason = str(obj.get("reason") or "").strip()
        try:
            conf = float(obj.get("confidence", 0.92 if is_syn else 0.85))
        except (TypeError, ValueError):
            conf = 0.92 if is_syn else 0.85
        conf = round(max(0.0, min(1.0, conf)), 4)
        if is_syn and mc and not is_placeholder_value(mc):
            return {
                "status": "MATCH",
                "matchedCanonical": mc,
                "reason": reason,
                "confidence": conf,
            }
        return {
            "status": "NONE",
            "matchedCanonical": None,
            "reason": reason,
            "confidence": conf,
        }
    # Legacy format fallback
    legacy = _parse_standard_guided_response(obj)
    return {
        "status": legacy["status"],
        "matchedCanonical": legacy["matchedCanonical"],
        "reason": "",
        "confidence": legacy["confidence"],
        "term": legacy["term"],
        "suggestedCanonical": legacy["suggestedCanonical"],
    }


def _format_group_summary(grp: dict[str, Any]) -> dict[str, Any]:
    return {
        "groupId": grp["id"],
        "groupCode": grp["groupCode"],
        "canonicalName": grp["canonicalName"],
        "scopeKey": grp["scopeKey"],
        "status": grp["status"],
    }


def _normalize_exact_code(attr: dict[str, Any], raw_val: Any) -> tuple[dict[str, Any], str]:
    """Normalize exact_code value (strip whitespace/hyphens/uppercase) while respecting regexPattern."""
    parse_cfg = dict(attr.get("parseConfig") or {})
    has_regex = bool(str(parse_cfg.get("regexPattern") or "").strip())
    effective_attr = {
        **attr,
        "valueType": "identifier",
        "parseConfig": {
            "stripSpaces": parse_cfg.get("stripSpaces", True),
            "stripPunctuation": parse_cfg.get("stripPunctuation", False),
            "uppercase": parse_cfg.get("uppercase", True),
            **({"regexPattern": parse_cfg["regexPattern"]} if has_regex else {}),
        },
    }
    raw_str = str(raw_val or "").strip()
    # Strip spaces and hyphens for canonical code display unless a regex pattern expects hyphens
    cleaned_for_parse = raw_str if has_regex else _HYPHEN_SPACE_RE.sub("", raw_str)
    parsed = parse_attribute_value(effective_attr, cleaned_for_parse)
    parsed["rawValue"] = raw_str
    norm_display = str(parsed.get("normalizedValue") or "").strip()
    alias_key = normalize_alias_key(norm_display or raw_str, strip_punctuation=True)
    return parsed, alias_key


def _match_canonical_in_chunk(
    matched_canonical: str | None,
    chunk_groups: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not matched_canonical:
        return None
    clean = str(matched_canonical).strip()
    if not clean:
        return None
    # Exact match first
    for g in chunk_groups:
        if str(g["canonicalName"]).strip() == clean:
            return g
    # Case-insensitive / NFKC normalized fallback
    norm = normalize_alias_key(clean)
    for g in chunk_groups:
        if normalize_alias_key(g["canonicalName"]) == norm:
            return g
    return None


def _parse_standard_guided_response(parsed_json: Any) -> dict[str, Any]:
    obj = parsed_json if isinstance(parsed_json, dict) else {}
    status = str(obj.get("status") or "MISSING").strip().upper()
    if status not in ("MATCH", "NONE", "MISSING"):
        status = "MISSING"
    matched_canonical = obj.get("matchedCanonical")
    if matched_canonical is not None:
        matched_canonical = str(matched_canonical).strip() or None
    term = obj.get("term")
    if term is not None:
        term = str(term).strip() or None
    suggested = obj.get("suggestedCanonical")
    if suggested is not None:
        suggested = str(suggested).strip() or None
    try:
        confidence = float(obj.get("confidence", 0.9 if status == "MATCH" else (0.8 if status == "NONE" else 0.0)))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = round(max(0.0, min(1.0, confidence)), 4)
    return {
        "status": status,
        "matchedCanonical": matched_canonical,
        "term": term,
        "suggestedCanonical": suggested,
        "confidence": confidence,
    }


async def run_tree_extraction(
    *,
    store: ProductIntelStore,
    model_client: ModelClient,
    profile: dict[str, Any],
    text: str,
    images: list[str],
    raw_item: dict[str, Any] | None = None,
    max_depth: int = MAX_TREE_DEPTH,
    chunk_concurrency: int = 4,
) -> dict[str, Any]:
    """Execute recursive N-level focused 2B extraction across the profile's routing tree."""
    started_all = time.perf_counter()
    profile_id = profile["id"]
    tree_data = store.get_profile_tree(profile_id)
    root_node = tree_data["root"]

    clean_text = str(text or "").strip()
    clean_images = [str(ref).strip() for ref in (images or []) if str(ref or "").strip()]
    chunk_sem = asyncio.Semaphore(max(1, int(chunk_concurrency)))

    attributes_out: dict[str, dict[str, Any]] = {}
    groups_out: dict[str, Any] = {}
    attr_traces: dict[str, dict[str, Any]] = {}
    matched_node_path: list[dict[str, Any]] = []
    visited_node_ids: set[str] = set()
    disabled_by_depth: dict[str, int] = {}
    overridden_by_depth: dict[str, int] = {}
    total_llm_calls = 0

    # Collect top-level sourceFieldHints across the tree so non-routing attributes can prevent
    # cross-attribute field bleed (e.g. a brand/series name containing a color word leaking into color).
    all_tree_source_fields: dict[str, set[str]] = {}
    all_tree_entity_fields: dict[str, set[str]] = {}

    def _collect_tree_fields(n: dict[str, Any]) -> None:
        for a in (n.get("attributes") or []):
            if not a.get("enabled", True):
                continue
            ac = str(a["code"])
            strat = _get_attr_strategy(a)
            s = all_tree_source_fields.setdefault(ac, set())
            es = all_tree_entity_fields.setdefault(ac, set())
            for h in (a.get("sourceFieldHints") or []):
                hk = str(h or "").strip()
                if hk and "." not in hk:
                    s.add(hk)
                    if strat == "standard_guided":
                        es.add(hk)
        for ch in (n.get("children") or []):
            _collect_tree_fields(ch)

    _collect_tree_fields(root_node)

    # In-run symmetric cache for Pairwise Verification Gate decisions:
    # (attr_code, scope_key, min_key, max_key) -> bool
    pair_verify_cache: dict[tuple[str, str, str, str], bool] = {}

    # Image preparation cache per budget_mode ("standard" | "ocr") + per-budget lock + summary trace
    prepared_img_cache: dict[str, tuple[list[PreparedImage], list[dict[str, Any]]]] = {}
    prepared_img_locks: dict[str, asyncio.Lock] = {}
    step2_image_trace: dict[str, Any] = {
        "triggered": False,
        "reason": "no_triggered_attributes",
        "triggeredAttrCodes": [],
        "budgetMode": None,
        "imageCount": 0,
        "processedImages": [],
        "imageErrors": [],
        "filledAttrCodes": [],
        "model": None,
        "tier": None,
        "thinkingMode": False,
        "latencyMs": 0.0,
        "perAttr": {},
    }

    async def _get_prepared_images(budget_mode: str) -> tuple[list[PreparedImage], list[dict[str, Any]]]:
        if budget_mode in prepared_img_cache:
            return prepared_img_cache[budget_mode]
        lock = prepared_img_locks.setdefault(budget_mode, asyncio.Lock())
        async with lock:
            if budget_mode in prepared_img_cache:
                return prepared_img_cache[budget_mode]
            image_budget = (model_client.settings or {}).get("imageBudget") or {}
            prepared, errors = await prepare_images(
                clean_images,
                budget_mode=budget_mode,
                image_budget=image_budget,
            )
            prepared_img_cache[budget_mode] = (prepared, errors)
            return prepared, errors

    async def _run_single_attr_vlm(attr: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
        nonlocal total_llm_calls
        if not clean_images:
            step2_image_trace["reason"] = "no_images_provided"
            return None, 0
        code = attr["code"]
        if code not in step2_image_trace["triggeredAttrCodes"]:
            step2_image_trace["triggeredAttrCodes"].append(code)

        img_cfg = attr.get("imageConfig") or {}
        needs_ocr = bool(img_cfg.get("requiresOcr"))
        budget_mode = "ocr" if needs_ocr else "standard"
        prepared_imgs, img_errors = await _get_prepared_images(budget_mode)
        step2_image_trace["budgetMode"] = budget_mode
        step2_image_trace["imageErrors"] = img_errors
        step2_image_trace["imageCount"] = len(prepared_imgs)
        step2_image_trace["processedImages"] = [
            {
                "index": img.index,
                "originalSize": list(img.originalSize),
                "processedSize": list(img.processedSize),
                "pixelArea": img.pixelArea,
                "budgetMode": img.budgetMode,
                "mimeType": img.mimeType,
                "sha256": img.sha256[:16],
            }
            for img in prepared_imgs
        ]
        if not prepared_imgs:
            step2_image_trace["reason"] = "all_images_failed_to_load"
            return None, 0

        step2_image_trace["triggered"] = True
        step2_image_trace["reason"] = "triggered"

        adv_cfg = (model_client.settings or {}).get("advancedModel") or {}
        image_budget = (model_client.settings or {}).get("imageBudget") or {}
        use_advanced = bool(adv_cfg.get("enabled")) and (
            needs_ocr or str(img_cfg.get("modelTier") or "") == "advanced"
        )
        vlm_tier = "advanced" if use_advanced else "default"
        use_thinking = (
            bool(adv_cfg.get("enableThinking", True))
            if use_advanced
            else (needs_ocr and bool(image_budget.get("useThinkingForOcr", True)))
        )

        sys_prompt = build_single_attr_image_system_prompt(attr)
        include_text_ctx = bool(img_cfg.get("includeTextContext", needs_ocr))
        has_visual_schema = isinstance(img_cfg.get("visualSchema"), list) and bool(img_cfg.get("visualSchema"))
        user_parts: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": img.dataUrl}} for img in prepared_imgs
        ]
        if include_text_ctx:
            user_text_prompt = (
                f"【已有商品文本参考】\n{clean_text[:1200] or '（空文本）'}\n\n"
                + (
                    f"请根据图片准确观察并填写属性【{attr['label']}】的视觉特征 observations。"
                    if has_visual_schema
                    else f"请根据图片准确识别并抽取属性：【{attr['label']}】。"
                )
            )
        else:
            user_text_prompt = (
                f"请仅依据图片中清晰可见的商品外观特征，准确填写属性【{attr['label']}】的 observations。"
                if has_visual_schema
                else f"请仅依据图片中清晰可见的商品外观特征，准确识别并抽取属性：【{attr['label']}】。"
            )
        user_parts.append({"type": "text", "text": user_text_prompt})

        total_llm_calls += 1
        res = await model_client.chat_completion(
            static_system_prompt=sys_prompt,
            user_content=user_parts,
            tier=vlm_tier,  # type: ignore[arg-type]
            thinking=use_thinking,
            expect_json=True,
        )
        step2_image_trace["model"] = res.model
        step2_image_trace["tier"] = res.tier
        step2_image_trace["thinkingMode"] = res.thinkingMode
        step2_image_trace["latencyMs"] = round(float(step2_image_trace["latencyMs"]) + res.latencyMs, 2)
        step2_image_trace["perAttr"][code] = {
            "budgetMode": budget_mode,
            "model": res.model,
            "tier": res.tier,
            "thinkingMode": res.thinkingMode,
            "includeTextContext": include_text_ctx,
            "latencyMs": round(res.latencyMs, 2),
        }

        obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
        # Support either flat {"rawValue": ...} or nested {"attributes": {code: {...}}}
        if isinstance(obj.get("attributes"), dict) and code in obj["attributes"]:
            obj = obj["attributes"][code] if isinstance(obj["attributes"][code], dict) else {"rawValue": obj["attributes"][code]}

        llm_status = str(obj.get("status") or "").strip().lower() or None
        raw_obs = obj.get("observations") if has_visual_schema and isinstance(obj.get("observations"), dict) else None
        ev = str(obj.get("evidence") or "").strip()
        step2_image_trace["perAttr"][code]["rawStatus"] = llm_status
        step2_image_trace["perAttr"][code]["rawEvidence"] = ev
        if raw_obs is not None:
            step2_image_trace["perAttr"][code]["observations"] = raw_obs

        if llm_status in ("missing", "ambiguous"):
            step2_image_trace["perAttr"][code]["mappedValue"] = None
            return None, 1

        if has_visual_schema:
            obs = raw_obs
            rules = img_cfg.get("visualRules") or []
            default_val = img_cfg.get("visualDefaultValue")
            if isinstance(obs, dict) and isinstance(rules, list) and rules:
                raw_val = _evaluate_visual_rules(obs, rules, default_value=default_val)
            else:
                raw_val = obj.get("rawValue") if "rawValue" in obj else obj.get("value")
        else:
            raw_val = obj.get("rawValue") if "rawValue" in obj else obj.get("value")

        step2_image_trace["perAttr"][code]["mappedValue"] = None if is_placeholder_value(raw_val) else str(raw_val).strip()
        if is_placeholder_value(raw_val):
            return None, 1
        raw_val_str = str(raw_val).strip()
        vlm_calls_used = 1

        # 1. Zero-cost deterministic self-contradiction guard (e.g. evidence contains "非皮革" while value is "皮革")
        if ev and _has_deterministic_evidence_negation(ev, raw_val_str):
            step2_image_trace["perAttr"][code]["evidenceConsistencyCalled"] = False
            step2_image_trace["perAttr"][code]["evidenceConsistencyPassed"] = False
            step2_image_trace["perAttr"][code]["evidenceConsistencyReason"] = "deterministic_negation_in_evidence"
            return None, vlm_calls_used

        # 2. Universal text-only Evidence-Observation-Value Consistency Gate (default True for visualSchema or opt-in)
        verify_consistency = bool(img_cfg.get("verifyEvidenceConsistency", has_visual_schema))
        if verify_consistency and ev:
            cons_sys = build_vlm_evidence_consistency_prompt(attr)
            obs_line = f"\n结构化观测（observations）：{json.dumps(raw_obs, ensure_ascii=False)}" if raw_obs is not None else ""
            total_llm_calls += 1
            vlm_calls_used += 1
            cons_res = await model_client.chat_completion(
                static_system_prompt=cons_sys,
                user_content=(
                    f"目标属性：{attr['label']}\n"
                    f"画面描述（evidence）：{ev}{obs_line}\n"
                    f"最终候选值（value）：{raw_val_str}\n"
                    "判断 evidence、observations 与 value 是否严格一致。"
                ),
                tier=vlm_tier,  # type: ignore[arg-type]
                thinking=False,
                expect_json=True,
            )
            cons_obj = cons_res.parsedJson if isinstance(cons_res.parsedJson, dict) else {}
            cons_flag = cons_obj.get("consistent")
            if isinstance(cons_flag, bool):
                cons_ok = cons_flag
            elif isinstance(cons_flag, str):
                cons_ok = cons_flag.strip().lower() in ("true", "yes", "1")
            else:
                cons_ok = True
            cons_reason = str(cons_obj.get("reason") or "").strip()
            step2_image_trace["perAttr"][code]["evidenceConsistencyCalled"] = True
            step2_image_trace["perAttr"][code]["evidenceConsistencyPassed"] = cons_ok
            step2_image_trace["perAttr"][code]["evidenceConsistencyReason"] = cons_reason
            step2_image_trace["latencyMs"] = round(float(step2_image_trace["latencyMs"]) + cons_res.latencyMs, 2)
            if not cons_ok:
                return None, vlm_calls_used

        img_idx = obj.get("imageIndex")
        if img_idx is not None:
            try:
                idx_num = int(img_idx)
                if ev and f"图{idx_num + 1}" not in ev and f"image {idx_num}" not in ev.lower():
                    ev = f"[图{idx_num + 1}] {ev}"
                elif not ev:
                    ev = f"[图{idx_num + 1}] 视觉识别"
            except (TypeError, ValueError):
                pass
        try:
            conf = float(obj.get("confidence", 0.88))
        except (TypeError, ValueError):
            conf = 0.88
        if code not in step2_image_trace["filledAttrCodes"]:
            step2_image_trace["filledAttrCodes"].append(code)
        return {
            "rawValue": raw_val,
            "evidence": ev or "[图1] 视觉补抽",
            "confidence": round(max(0.0, min(1.0, conf)), 4),
            "llmStatus": llm_status,
        }, vlm_calls_used

    async def _run_standard_guided_llm(
        *,
        attr: dict[str, Any],
        scope_key: str,
        user_input_text: str,
        grounding_text: str | None = None,
        source_val_str: str | None = None,
        pre_extracted_value: str | None = None,
        pre_extracted_evidence: str | None = None,
        pre_extracted_confidence: float = 0.9,
    ) -> dict[str, Any]:
        """Run decoupled 2-stage standard_guided 2B flow + universal Pairwise Verification Gate:
        Stage 1: Candidate-free focused extraction + field-attribution grounding guard.
        Stage 1.5: Instant alias dict lookup (exact raw hit = 0 calls; non-trivial rewrite hit = Pairwise Gate).
        Stage 2: Chunked canonical-only synonym alignment (ZERO aliases in prompt) + tie-breaker.
        Stage 2.5: Focused Pairwise Verification Gate (Thinking escalation on cross-script pairs) + auto-alias.
        """
        nonlocal total_llm_calls
        code = attr["code"]
        max_groups = max(5, min(200, int(attr.get("maxGroupsPerCall") or 40)))
        auto_alias_enabled = bool(attr.get("autoAliasEnabled", True))
        auto_alias_max_len = max(1, min(200, int(attr.get("autoAliasMaxLen") or 20)))
        allow_coarse_grouping = bool((attr.get("groupingConfig") or {}).get("allowCoarseGrouping", False))
        pair_verify_thinking_mode = str(
            (attr.get("groupingConfig") or {}).get("pairVerifyThinking") or "cross_script"
        ).strip().lower()
        cross_script_merge_policy = str(
            (attr.get("groupingConfig") or {}).get("crossScriptMergePolicy") or "verified"
        ).strip().lower()
        reject_digits = bool((attr.get("parseConfig") or {}).get("rejectDigits", False))
        new_status = _get_new_group_status(attr)
        model_tier = _get_model_tier(attr)
        eff_grounding_text = grounding_text if grounding_text is not None else user_input_text

        # Active groups sorted deterministically by groupCode (ZERO aliases loaded or placed in prompt!)
        active_groups = store.list_groups(
            profile_id=profile_id,
            attr_code=code,
            scope_key=scope_key,
            status="active",
            include_aliases=False,
        )
        llm_calls_here = 0
        pair_verify_called = False
        pair_verify_rejected = False
        pair_verify_events: list[dict[str, Any]] = []

        async def _verify_pair(term_a: str, term_b: str) -> bool:
            nonlocal total_llm_calls, llm_calls_here, pair_verify_called, pair_verify_rejected
            ka = normalize_alias_key(term_a)
            kb = normalize_alias_key(term_b)
            if not ka or not kb or ka == kb:
                return True
            if _is_bilingual_slash_component(term_a, term_b) or _is_bilingual_slash_component(term_b, term_a):
                return True
            # High-cardinality cross-script guard: when `crossScriptMergePolicy == "grounded_only"`,
            # never allow an ungrounded cross-script merge (e.g. English term into an unrelated Chinese group
            # from another product) unless BOTH terms are explicitly co-grounded in the current product text!
            if cross_script_merge_policy == "grounded_only" and _is_cross_script_pair(term_a, term_b):
                both_grounded = bool(
                    clean_text
                    and is_evidence_grounded_in_text(term_a, clean_text)
                    and is_evidence_grounded_in_text(term_b, clean_text)
                )
                if not both_grounded:
                    pair_verify_called = True
                    pair_verify_rejected = True
                    pair_verify_events.append(
                        {
                            "termA": term_a,
                            "termB": term_b,
                            "thinking": False,
                            "same": False,
                            "reason": "ungrounded_cross_script_blocked",
                            "cached": False,
                            "fallbackUsed": False,
                        }
                    )
                    return False
                pair_verify_called = True
                pair_verify_events.append(
                    {
                        "termA": term_a,
                        "termB": term_b,
                        "thinking": False,
                        "same": True,
                        "reason": "co_grounded_bilingual_in_item",
                        "cached": False,
                        "fallbackUsed": False,
                    }
                )
                return True
            pair_key = (code, scope_key, min(ka, kb), max(ka, kb))
            if pair_key in pair_verify_cache:
                cached = pair_verify_cache[pair_key]
                pair_verify_called = True
                if not cached:
                    pair_verify_rejected = True
                pair_verify_events.append(
                    {
                        "termA": term_a,
                        "termB": term_b,
                        "thinking": False,
                        "same": cached,
                        "reason": "cached",
                        "cached": True,
                        "fallbackUsed": False,
                    }
                )
                return cached
            pair_verify_called = True
            pv_sys = build_standard_guided_pair_verify_prompt(attr)
            if pair_verify_thinking_mode == "always":
                use_thinking_pair = True
            elif pair_verify_thinking_mode == "never":
                use_thinking_pair = False
            else:
                use_thinking_pair = _is_cross_script_pair(term_a, term_b)

            fallback_used = False
            total_llm_calls += 1
            llm_calls_here += 1
            try:
                pv_res = await model_client.chat_completion(
                    static_system_prompt=pv_sys,
                    user_content=f"值A：{term_a}\n值B：{term_b}\n判断值A与值B是否严格等价。",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=use_thinking_pair,
                    expect_json=True,
                    max_completion_tokens_override=4096 if use_thinking_pair else None,
                    retry_on_truncation=not use_thinking_pair,
                )
            except ModelTruncationError:
                # Thinking mode hit token limit / reasoning loop -> gracefully fall back to fast Instruct
                fallback_used = True
                use_thinking_pair = False
                total_llm_calls += 1
                llm_calls_here += 1
                pv_res = await model_client.chat_completion(
                    static_system_prompt=pv_sys,
                    user_content=f"值A：{term_a}\n值B：{term_b}\n判断值A与值B是否严格等价。",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=False,
                    expect_json=True,
                )
            pv_parsed = _parse_pair_verify_response(pv_res.parsedJson)
            same = bool(pv_parsed["same"])
            pair_verify_cache[pair_key] = same
            if not same:
                pair_verify_rejected = True
            pair_verify_events.append(
                {
                    "termA": term_a,
                    "termB": term_b,
                    "thinking": use_thinking_pair,
                    "same": same,
                    "reason": pv_parsed.get("reason", ""),
                    "cached": False,
                    "fallbackUsed": fallback_used,
                }
            )
            return same

        def _missing_result(chunk_count: int = 0, tb_called: bool = False) -> dict[str, Any]:
            return {
                "status": "missing",
                "rawValue": None,
                "normalizedValue": None,
                "parsedValue": None,
                "evidence": "",
                "confidence": 0.0,
                "group": None,
                "path": "missing",
                "chunkCount": chunk_count,
                "candidateGroupCount": len(active_groups),
                "tieBreakerCalled": tb_called,
                "pairVerifyCalled": pair_verify_called,
                "pairVerifyRejected": pair_verify_rejected,
                "pairVerifyEvents": list(pair_verify_events),
                "autoAliasAdded": False,
                "autoAliasTerm": None,
                "llmCallCount": llm_calls_here,
                "created": False,
            }

        def _write_clean_aliases(
            group_id: str,
            candidates: list[str | None],
            *,
            conf: float,
            source_tag: str = "auto_llm",
        ) -> tuple[bool, str | None]:
            added_any = False
            first_added: str | None = None
            for cand in dict.fromkeys(str(c).strip() for c in candidates if c and str(c).strip()):
                if auto_alias_enabled and is_clean_auto_alias(cand, confidence=conf, max_len=auto_alias_max_len):
                    alias_obj, newly_added = store.upsert_alias_and_hit(
                        profile_id=profile_id,
                        attr_code=code,
                        scope_key=scope_key,
                        group_id=group_id,
                        raw_alias=cand,
                        source=source_tag,
                        create_if_missing=True,
                    )
                    if newly_added and alias_obj is not None and not added_any:
                        added_any = True
                        first_added = alias_obj["rawAlias"]
                elif not is_placeholder_value(cand):
                    store.upsert_alias_and_hit(
                        profile_id=profile_id,
                        attr_code=code,
                        scope_key=scope_key,
                        group_id=group_id,
                        raw_alias=cand,
                        source=source_tag,
                        create_if_missing=False,
                    )
            return added_any, first_added

        # ------------------------------------------------------------------
        # Stage 1: Candidate-free focused extraction (skipped for pre_extracted visual value)
        # ------------------------------------------------------------------
        raw_term: str | None = None
        norm_term_val: str | None = None
        extract_evidence = ""
        extract_conf = pre_extracted_confidence
        legacy_direct_match: str | None = None

        if pre_extracted_value is not None:
            clean_vis = str(pre_extracted_value).strip()
            if is_placeholder_value(clean_vis):
                return _missing_result()
            raw_term = clean_vis
            norm_term_val = clean_vis
            extract_evidence = str(pre_extracted_evidence or clean_vis).strip()
        else:
            ext_sys = build_standard_guided_extract_prompt(attr)
            total_llm_calls += 1
            llm_calls_here += 1
            ext_res = await model_client.chat_completion(
                static_system_prompt=ext_sys,
                user_content=f"【商品信息】\n{user_input_text or '（空文本）'}",
                tier=model_tier,  # type: ignore[arg-type]
                thinking=False,
                expect_json=True,
            )
            ext = _parse_standard_guided_extract_response(ext_res.parsedJson)
            if not ext["found"]:
                return _missing_result()
            # Reject zero/very-low confidence Stage 1 guesses so visual supplement can verify instead
            if float(ext.get("confidence", 0.0)) < 0.35:
                return _missing_result()
            raw_term = ext["rawTerm"]
            norm_term_val = ext["normalizedTerm"] or raw_term
            extract_evidence = ext["evidence"] or str(raw_term or "")
            extract_conf = float(ext["confidence"])
            legacy_direct_match = ext.get("legacyMatchedCanonical")

            # Block alphanumeric identifier codes leaked into digit-free taxonomy attributes (e.g. caliber in movement_type)
            if reject_digits and (
                (raw_term and _DIGIT_RE.search(raw_term)) or (norm_term_val and _DIGIT_RE.search(norm_term_val))
            ):
                return _missing_result()

            # Grounding guard: verify evidence/rawTerm is genuinely grounded in the allowed text
            # (excluding spans belonging exclusively to other sibling attributes' source fields).
            if ext.get("hasEvidenceKey"):
                if eff_grounding_text != user_input_text:
                    # Sibling-attribute spans were masked out: require `rawTerm` itself to appear outside excluded spans!
                    grounded = is_evidence_grounded_in_text(raw_term, eff_grounding_text)
                else:
                    grounded = is_evidence_grounded_in_text(ext.get("evidence"), eff_grounding_text) or (
                        is_evidence_grounded_in_text(raw_term, eff_grounding_text)
                    )
                if not grounded:
                    return _missing_result()

                # Block alphanumeric identifier codes rewritten into unrelated digitless CJK taxonomy words
                if raw_term and norm_term_val and is_alphanumeric_code_to_cjk_hallucination(raw_term, norm_term_val, user_input_text):
                    return _missing_result()

                # Deterministic `parseConfig` cleanup (stripQuotes / stripParentAttrPrefix / stripPatterns / stripSuffixes)
                if norm_term_val:
                    norm_term_val = _apply_parse_config_term_cleanup(norm_term_val, attr, groups_out, attributes_out)
                    if not norm_term_val:
                        return _missing_result()

                # Guard against implausible CJK rewrites (e.g. rewriting one entity to an unrelated entity),
                # bypassed only for attributes explicitly configured for coarse taxonomy bucketing.
                if (
                    not allow_coarse_grouping
                    and raw_term
                    and norm_term_val
                    and not is_cjk_rewrite_plausible(raw_term, norm_term_val, user_input_text)
                ):
                    if source_val_str is not None:
                        norm_term_val = _apply_parse_config_term_cleanup(raw_term, attr, groups_out, attributes_out)
                    else:
                        return _missing_result()

        if is_placeholder_value(raw_term) and is_placeholder_value(norm_term_val):
            return _missing_result()
        if is_placeholder_value(raw_term):
            raw_term = norm_term_val
        if is_placeholder_value(norm_term_val):
            norm_term_val = raw_term
        assert raw_term is not None and norm_term_val is not None

        # Track whether `norm_term_val` differs solely due to deterministic `parseConfig` cleanup
        cleaned_raw = _apply_parse_config_term_cleanup(raw_term, attr, groups_out, attributes_out)
        if not cleaned_raw and normalize_alias_key(norm_term_val) == normalize_alias_key(raw_term):
            return _missing_result()
        cleaned_raw = cleaned_raw or norm_term_val

        # ------------------------------------------------------------------
        # Stage 1.5: Instant alias dict lookup BEFORE Stage 2
        #   - Direct `raw_term` / `cleaned_raw` hit: already verified -> 0 LLM calls!
        #   - Semantic rewrite (`norm_term_val != cleaned_raw`) hit: MUST pass Pairwise Gate!
        # ------------------------------------------------------------------
        for direct_probe in dict.fromkeys([raw_term, cleaned_raw]):
            if not direct_probe or is_placeholder_value(direct_probe):
                continue
            direct_hit = store.lookup_alias(
                profile_id,
                code,
                scope_key,
                normalize_alias_key(direct_probe),
                record_hit=True,
            )
            if direct_hit is not None:
                extra_aliases = [
                    v
                    for v in (raw_term, cleaned_raw, source_val_str)
                    if v and normalize_alias_key(v) != normalize_alias_key(direct_probe)
                ]
                auto_added, auto_term = (
                    _write_clean_aliases(direct_hit["id"], extra_aliases, conf=extract_conf)
                    if extra_aliases
                    else (False, None)
                )
                return {
                    "status": "ok",
                    "rawValue": raw_term,
                    "normalizedValue": direct_hit["canonicalName"],
                    "parsedValue": direct_hit["canonicalName"],
                    "evidence": extract_evidence or raw_term,
                    "confidence": extract_conf,
                    "group": direct_hit,
                    "path": "dict_recheck_hit",
                    "chunkCount": 0,
                    "candidateGroupCount": len(active_groups),
                    "tieBreakerCalled": False,
                    "pairVerifyCalled": pair_verify_called,
                    "pairVerifyRejected": pair_verify_rejected,
                    "pairVerifyEvents": list(pair_verify_events),
                    "autoAliasAdded": auto_added,
                    "autoAliasTerm": auto_term,
                    "llmCallCount": llm_calls_here,
                    "created": False,
                }

        if not legacy_direct_match and normalize_alias_key(norm_term_val) != normalize_alias_key(cleaned_raw):
            norm_hit = store.lookup_alias(
                profile_id,
                code,
                scope_key,
                normalize_alias_key(norm_term_val),
                record_hit=False,
            )
            if norm_hit is not None:
                # Never allow an unverified Stage 1 rewrite to merge or write a permanent alias
                # (unless the attribute explicitly enables coarse taxonomy bucketing).
                if allow_coarse_grouping or await _verify_pair(cleaned_raw, norm_hit["canonicalName"]):
                    store.lookup_alias(
                        profile_id,
                        code,
                        scope_key,
                        normalize_alias_key(norm_term_val),
                        record_hit=True,
                    )
                    extra_aliases = [
                        v
                        for v in (raw_term, cleaned_raw, source_val_str)
                        if v and normalize_alias_key(v) != normalize_alias_key(norm_hit["canonicalName"])
                    ]
                    auto_added, auto_term = (
                        _write_clean_aliases(norm_hit["id"], extra_aliases, conf=extract_conf)
                        if extra_aliases
                        else (False, None)
                    )
                    return {
                        "status": "ok",
                        "rawValue": raw_term,
                        "normalizedValue": norm_hit["canonicalName"],
                        "parsedValue": norm_hit["canonicalName"],
                        "evidence": extract_evidence or raw_term,
                        "confidence": extract_conf,
                        "group": norm_hit,
                        "path": "dict_recheck_hit",
                        "chunkCount": 0,
                        "candidateGroupCount": len(active_groups),
                        "tieBreakerCalled": False,
                        "pairVerifyCalled": pair_verify_called,
                        "pairVerifyRejected": pair_verify_rejected,
                        "pairVerifyEvents": list(pair_verify_events),
                        "autoAliasAdded": auto_added,
                        "autoAliasTerm": auto_term,
                        "llmCallCount": llm_calls_here,
                        "created": False,
                    }
                else:
                    # Pairwise gate rejected the Stage 1 rewrite (e.g. generic vs specific subtype).
                    if _terms_share_root(cleaned_raw, norm_term_val) or source_val_str is not None:
                        norm_term_val = cleaned_raw
                    else:
                        return _missing_result()

        # ------------------------------------------------------------------
        # Stage 2: Chunked canonical-only synonym alignment (ONLY when active_groups is non-empty!)
        # ------------------------------------------------------------------
        chunks: list[list[dict[str, Any]]] = (
            [active_groups[i : i + max_groups] for i in range(0, len(active_groups), max_groups)]
            if active_groups
            else []
        )
        tie_breaker_called = False
        used_legacy_direct_match = False
        chosen_group: dict[str, Any] | None = None
        chosen_conf = extract_conf

        if chunks:
            async def _call_chunk(chunk_grps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                nonlocal total_llm_calls, llm_calls_here
                canon_names = [str(g["canonicalName"]) for g in chunk_grps]
                sys_prompt = build_standard_guided_match_prompt(attr, canon_names, is_tiebreaker=False)
                async with chunk_sem:
                    total_llm_calls += 1
                    llm_calls_here += 1
                    res = await model_client.chat_completion(
                        static_system_prompt=sys_prompt,
                        user_content=f"待归组词：{norm_term_val}",
                        tier=model_tier,  # type: ignore[arg-type]
                        thinking=False,
                        expect_json=True,
                    )
                return chunk_grps, _parse_standard_guided_match_response(res.parsedJson)

            chunk_results = await asyncio.gather(*(_call_chunk(ch) for ch in chunks))

            matched_by_gid: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            for chunk_grps, parsed in chunk_results:
                if parsed["status"] == "MATCH":
                    matched_grp = _match_canonical_in_chunk(parsed["matchedCanonical"], chunk_grps)
                    if matched_grp is not None:
                        prev = matched_by_gid.get(matched_grp["id"])
                        if prev is None or parsed["confidence"] > prev[1]["confidence"]:
                            matched_by_gid[matched_grp["id"]] = (matched_grp, parsed)

            if len(matched_by_gid) == 1:
                chosen_group, chosen_m = next(iter(matched_by_gid.values()))
                chosen_conf = float(chosen_m.get("confidence", extract_conf))
            elif len(matched_by_gid) >= 2:
                tie_breaker_called = True
                winners_sorted = sorted(
                    matched_by_gid.values(),
                    key=lambda pair: str(pair[0]["groupCode"]),
                )
                winner_groups = [pair[0] for pair in winners_sorted]
                winner_canonicals = [str(g["canonicalName"]) for g in winner_groups]
                tb_sys = build_standard_guided_match_prompt(attr, winner_canonicals, is_tiebreaker=True)
                total_llm_calls += 1
                llm_calls_here += 1
                tb_res = await model_client.chat_completion(
                    static_system_prompt=tb_sys,
                    user_content=f"待归组词：{norm_term_val}",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=False,
                    expect_json=True,
                )
                tb_parsed = _parse_standard_guided_match_response(tb_res.parsedJson)
                if tb_parsed["status"] == "MATCH":
                    tb_match = _match_canonical_in_chunk(tb_parsed["matchedCanonical"], winner_groups)
                    if tb_match is not None:
                        chosen_group = tb_match
                        chosen_conf = float(tb_parsed.get("confidence", extract_conf))
            elif legacy_direct_match and len(matched_by_gid) == 0:
                # Defensive support for legacy single-call mocks that return MATCH in Stage 1
                lm = _match_canonical_in_chunk(legacy_direct_match, active_groups)
                if lm is not None:
                    chosen_group = lm
                    used_legacy_direct_match = True

        # Stage 2.5: Focused Pairwise Merge Verification Gate (100% domain-agnostic)
        # Fires whenever Stage 2 proposes merging two distinct strings (with Thinking escalation on cross-script pairs).
        if (
            chosen_group is not None
            and not used_legacy_direct_match
            and not allow_coarse_grouping
            and normalize_alias_key(norm_term_val) != normalize_alias_key(chosen_group["canonicalName"])
        ):
            if not await _verify_pair(norm_term_val, chosen_group["canonicalName"]):
                chosen_group = None

        if chosen_group is not None:
            resolved = store.resolve_group_redirect(chosen_group["id"]) or chosen_group
            auto_alias_added, auto_alias_term = _write_clean_aliases(
                resolved["id"],
                [raw_term, norm_term_val, source_val_str],
                conf=chosen_conf,
                source_tag="auto_llm",
            )
            return {
                "status": "ok",
                "rawValue": raw_term,
                "normalizedValue": resolved["canonicalName"],
                "parsedValue": resolved["canonicalName"],
                "evidence": extract_evidence or raw_term,
                "confidence": chosen_conf,
                "group": resolved,
                "path": "standard_guided_tiebreak" if tie_breaker_called else "standard_guided",
                "chunkCount": len(chunks),
                "candidateGroupCount": len(active_groups),
                "tieBreakerCalled": tie_breaker_called,
                "pairVerifyCalled": pair_verify_called,
                "pairVerifyRejected": pair_verify_rejected,
                "pairVerifyEvents": list(pair_verify_events),
                "autoAliasAdded": auto_alias_added,
                "autoAliasTerm": auto_alias_term,
                "llmCallCount": llm_calls_here,
                "created": False,
            }

        # 0 chunks matched (or proposed merge rejected by pairwise verifier) -> atomically create a new group.
        # Verify any non-trivial Stage 1 rewrite before naming a new group differently from `cleaned_raw`.
        if (
            not legacy_direct_match
            and not allow_coarse_grouping
            and normalize_alias_key(norm_term_val) != normalize_alias_key(cleaned_raw)
        ):
            if not await _verify_pair(cleaned_raw, norm_term_val):
                if _terms_share_root(cleaned_raw, norm_term_val) or source_val_str is not None:
                    norm_term_val = cleaned_raw
                else:
                    return _missing_result(chunk_count=len(chunks), tb_called=tie_breaker_called)

        # Guard: never allow canonical_name to collide with an existing rejected canonical name.
        existing_canon_keys = {normalize_alias_key(g["canonicalName"]) for g in active_groups}
        canonical_for_new = norm_term_val
        if normalize_alias_key(canonical_for_new) in existing_canon_keys:
            canonical_for_new = cleaned_raw

        norm_alias_key = normalize_alias_key(raw_term)
        grp, created = store.create_group_for_value_atomic(
            profile_id=profile_id,
            attr_code=code,
            scope_key=scope_key,
            raw_value=raw_term,
            normalized_alias=norm_alias_key,
            canonical_name=canonical_for_new,
            status=new_status,
            alias_source="auto_new",
        )
        # Also attach clean source_val (e.g. bilingual 'ACME/星辰') so future rows hit Stage 0 dict_hit!
        if created and source_val_str and normalize_alias_key(source_val_str) not in (
            norm_alias_key,
            normalize_alias_key(canonical_for_new),
        ):
            _write_clean_aliases(grp["id"], [source_val_str], conf=extract_conf, source_tag="auto_source")

        path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_recheck_hit"
        return {
            "status": "ok",
            "rawValue": raw_term,
            "normalizedValue": grp["canonicalName"],
            "parsedValue": grp["canonicalName"],
            "evidence": extract_evidence or raw_term,
            "confidence": extract_conf,
            "group": grp,
            "path": path,
            "chunkCount": len(chunks),
            "candidateGroupCount": len(active_groups),
            "tieBreakerCalled": tie_breaker_called,
            "pairVerifyCalled": pair_verify_called,
            "pairVerifyRejected": pair_verify_rejected,
            "pairVerifyEvents": list(pair_verify_events),
            "autoAliasAdded": False,
            "autoAliasTerm": None,
            "llmCallCount": llm_calls_here,
            "created": created,
        }

    async def _execute_attribute(
        attr: dict[str, Any],
        node: dict[str, Any],
        depth: int,
    ) -> list[str]:
        """Execute one attribute on `node`. Returns list of resolved groupIds (for child routing)."""
        nonlocal total_llm_calls
        t0 = time.perf_counter()
        code = attr["code"]
        strategy = _get_attr_strategy(attr)
        scope_key = compute_composite_scope_key(attr, groups_out, attributes_out)
        source_hints = list(attr.get("sourceFieldHints") or [])
        matched_field, source_val = _extract_source_field_value(raw_item, source_hints)
        new_status = _get_new_group_status(attr)
        model_tier = _get_model_tier(attr)

        resolved_group_ids: list[str] = []
        image_supplemented = False
        attr_llm_calls = 0

        # ==================================================================
        # Strategy 1: standard_guided
        # ==================================================================
        if strategy == "standard_guided":
            reject_digits_s0 = bool((attr.get("parseConfig") or {}).get("rejectDigits", False))
            # 1a. Source-field dictionary fast-path (0 LLM calls!)
            if source_val is not None:
                vals_to_check = source_val if isinstance(source_val, list) else [source_val]
                if not attr.get("multiValue"):
                    vals_to_check = vals_to_check[:1]
                dict_hits: list[tuple[str, dict[str, Any]]] = []
                all_hit = True
                for sv in vals_to_check:
                    sv_str = str(sv).strip()
                    if reject_digits_s0 and _DIGIT_RE.search(sv_str):
                        all_hit = False
                        break
                    hit = store.lookup_alias(
                        profile_id,
                        code,
                        scope_key,
                        normalize_alias_key(sv_str),
                        record_hit=True,
                    )
                    if hit is None:
                        cleaned_sv = _apply_parse_config_term_cleanup(sv_str, attr, groups_out, attributes_out)
                        if cleaned_sv and normalize_alias_key(cleaned_sv) != normalize_alias_key(sv_str):
                            hit = store.lookup_alias(
                                profile_id,
                                code,
                                scope_key,
                                normalize_alias_key(cleaned_sv),
                                record_hit=True,
                            )
                    if hit is not None:
                        dict_hits.append((sv_str, hit))
                    else:
                        all_hit = False
                        break
                if all_hit and dict_hits:
                    if attr.get("multiValue"):
                        attributes_out[code] = {
                            "code": code,
                            "label": attr["label"],
                            "valueType": attr.get("valueType", "enum"),
                            "rawValue": [v for v, _ in dict_hits],
                            "normalizedValue": [g["canonicalName"] for _, g in dict_hits],
                            "parsedValue": [g["canonicalName"] for _, g in dict_hits],
                            "evidence": f"源字段 {matched_field}: {', '.join(v for v, _ in dict_hits)}",
                            "confidence": 1.0,
                            "source": "source_field",
                            "status": "ok",
                            "warning": None,
                        }
                        groups_out[code] = [_format_group_summary(g) for _, g in dict_hits]
                        resolved_group_ids = [g["id"] for _, g in dict_hits]
                    else:
                        sv_str, hit_grp = dict_hits[0]
                        attributes_out[code] = {
                            "code": code,
                            "label": attr["label"],
                            "valueType": attr.get("valueType", "enum"),
                            "rawValue": sv_str,
                            "normalizedValue": hit_grp["canonicalName"],
                            "parsedValue": hit_grp["canonicalName"],
                            "evidence": f"源字段 {matched_field}: {sv_str}",
                            "confidence": 1.0,
                            "source": "source_field",
                            "status": "ok",
                            "warning": None,
                        }
                        groups_out[code] = _format_group_summary(hit_grp)
                        resolved_group_ids = [hit_grp["id"]]

                    attr_traces[code] = {
                        "nodeId": node["id"],
                        "nodeName": node["name"],
                        "depth": depth,
                        "strategy": strategy,
                        "path": "dict_hit",
                        "scopeKey": scope_key,
                        "groupId": resolved_group_ids[0],
                        "groupCode": dict_hits[0][1]["groupCode"],
                        "canonicalName": dict_hits[0][1]["canonicalName"],
                        "chunkCount": 0,
                        "candidateGroupCount": 0,
                        "tieBreakerCalled": False,
                        "autoAliasAdded": False,
                        "autoAliasTerm": None,
                        "sourceField": matched_field,
                        "imageSupplemented": False,
                        "llmCalled": False,
                        "llmCallCount": 0,
                        "created": False,
                        "confidence": 1.0,
                        "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                    }
                    return resolved_group_ids

            # 1b. Decoupled 2-stage standard_guided matching (with cross-attribute field isolation!)
            eff_input = clean_text
            grounding_text = clean_text
            sv_clean_str: str | None = None
            if source_val is not None and matched_field:
                sv_fmt = ", ".join(str(x) for x in source_val) if isinstance(source_val, list) else str(source_val)
                if not isinstance(source_val, list):
                    sv_clean_str = sv_fmt.strip() or None
                # Always annotate the matched source field with the attribute's own human-readable label
                # so the model recognizes dataset-specific field names without putting column names in hints.
                label_header = f"{attr['label']}: {sv_fmt}"
                if label_header not in eff_input:
                    eff_input = f"{label_header}\n{eff_input}".strip()
                grounding_text = eff_input
            elif depth > 0:
                # Non-root leaf attribute without its own source field: strip standalone lines belonging
                # exclusively to other attributes' source fields and mask their long values (>= 4 chars)
                # from grounding text so brand/series/model words cannot bleed into unrelated attributes.
                own_fields = all_tree_source_fields.get(code, set())
                other_fields: set[str] = set()
                other_entity_fields: set[str] = set()
                for ac_other, fset in all_tree_source_fields.items():
                    if ac_other != code:
                        other_fields.update(fset - own_fields)
                for ac_other, fset in all_tree_entity_fields.items():
                    if ac_other != code:
                        other_entity_fields.update(fset - own_fields)
                if other_fields:
                    kept_lines: list[str] = []
                    excluded_spans: list[str] = []
                    for ln in clean_text.splitlines():
                        colon_pos = ln.find(":")
                        if colon_pos > 0:
                            fk = ln[:colon_pos].strip()
                            fv = ln[colon_pos + 1 :].strip()
                            if fk in other_fields:
                                if fk in other_entity_fields:
                                    excluded_spans.extend(_expand_maskable_spans(fv))
                                continue
                        kept_lines.append(ln)
                    if isinstance(raw_item, dict):
                        for fk in other_entity_fields:
                            rv = raw_item.get(fk)
                            if isinstance(rv, str):
                                excluded_spans.extend(_expand_maskable_spans(rv))
                    eff_input = "\n".join(kept_lines).strip() or clean_text
                    masked = eff_input
                    for sp in sorted(set(excluded_spans), key=len, reverse=True):
                        masked = re.sub(re.escape(sp), " ", masked, flags=re.IGNORECASE)
                    grounding_text = masked

            sg_res = await _run_standard_guided_llm(
                attr=attr,
                scope_key=scope_key,
                user_input_text=eff_input,
                grounding_text=grounding_text,
                source_val_str=sv_clean_str,
            )
            attr_llm_calls += int(sg_res.get("llmCallCount") or 0)

            attributes_out[code] = {
                "code": code,
                "label": attr["label"],
                "valueType": attr.get("valueType", "enum"),
                "rawValue": sg_res["rawValue"],
                "normalizedValue": sg_res["normalizedValue"],
                "parsedValue": sg_res["parsedValue"],
                "evidence": sg_res["evidence"],
                "confidence": sg_res["confidence"],
                "source": "text",
                "status": sg_res["status"],
                "warning": None,
            }
            if sg_res["group"] is not None:
                groups_out[code] = _format_group_summary(sg_res["group"])
                resolved_group_ids = [sg_res["group"]["id"]]

            # 1c. Per-attribute on-demand VLM image supplement
            if clean_images and _should_trigger_image(attr, attributes_out[code]):
                vlm_out, vlm_calls = await _run_single_attr_vlm(attr)
                attr_llm_calls += vlm_calls
                if vlm_out is not None:
                    image_supplemented = True
                    vis_str = str(vlm_out["rawValue"]).strip()
                    vis_hit = store.lookup_alias(
                        profile_id,
                        code,
                        scope_key,
                        normalize_alias_key(vis_str),
                        record_hit=True,
                    )
                    if vis_hit is not None:
                        sg_res = {
                            "status": "ok",
                            "rawValue": vis_str,
                            "normalizedValue": vis_hit["canonicalName"],
                            "parsedValue": vis_hit["canonicalName"],
                            "evidence": vlm_out["evidence"],
                            "confidence": vlm_out["confidence"],
                            "group": vis_hit,
                            "path": "dict_hit",
                            "chunkCount": sg_res["chunkCount"],
                            "candidateGroupCount": sg_res["candidateGroupCount"],
                            "tieBreakerCalled": sg_res["tieBreakerCalled"],
                            "pairVerifyCalled": sg_res.get("pairVerifyCalled", False),
                            "pairVerifyRejected": sg_res.get("pairVerifyRejected", False),
                            "pairVerifyEvents": list(sg_res.get("pairVerifyEvents") or []),
                            "autoAliasAdded": False,
                            "autoAliasTerm": None,
                            "llmCallCount": sg_res["llmCallCount"],
                            "created": False,
                        }
                    else:
                        sg_vis = await _run_standard_guided_llm(
                            attr=attr,
                            scope_key=scope_key,
                            user_input_text=clean_text,
                            pre_extracted_value=vis_str,
                            pre_extracted_evidence=vlm_out["evidence"],
                            pre_extracted_confidence=vlm_out["confidence"],
                        )
                        attr_llm_calls += int(sg_vis.get("llmCallCount") or 0)
                        if sg_vis["status"] != "missing":
                            sg_vis["rawValue"] = vis_str
                            sg_vis["evidence"] = vlm_out["evidence"]
                            sg_vis["confidence"] = vlm_out["confidence"]
                            sg_res = sg_vis

                    attributes_out[code] = {
                        "code": code,
                        "label": attr["label"],
                        "valueType": attr.get("valueType", "enum"),
                        "rawValue": sg_res["rawValue"],
                        "normalizedValue": sg_res["normalizedValue"],
                        "parsedValue": sg_res["parsedValue"],
                        "evidence": sg_res["evidence"],
                        "confidence": sg_res["confidence"],
                        "source": "image",
                        "status": sg_res["status"],
                        "warning": None,
                    }
                    if sg_res["group"] is not None:
                        groups_out[code] = _format_group_summary(sg_res["group"])
                        resolved_group_ids = [sg_res["group"]["id"]]

            final_grp = sg_res.get("group")
            attr_traces[code] = {
                "nodeId": node["id"],
                "nodeName": node["name"],
                "depth": depth,
                "strategy": strategy,
                "path": sg_res["path"],
                "scopeKey": scope_key,
                "groupId": final_grp["id"] if final_grp else None,
                "groupCode": final_grp["groupCode"] if final_grp else None,
                "canonicalName": final_grp["canonicalName"] if final_grp else None,
                "chunkCount": sg_res["chunkCount"],
                "candidateGroupCount": sg_res["candidateGroupCount"],
                "tieBreakerCalled": sg_res["tieBreakerCalled"],
                "pairVerifyCalled": bool(sg_res.get("pairVerifyCalled")),
                "pairVerifyRejected": bool(sg_res.get("pairVerifyRejected")),
                "pairVerifyEvents": list(sg_res.get("pairVerifyEvents") or []),
                "autoAliasAdded": sg_res["autoAliasAdded"],
                "autoAliasTerm": sg_res["autoAliasTerm"],
                "sourceField": matched_field,
                "imageSupplemented": image_supplemented,
                "llmCalled": attr_llm_calls > 0,
                "llmCallCount": attr_llm_calls,
                "created": bool(sg_res["created"]),
                "confidence": sg_res["confidence"],
                "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return resolved_group_ids

        # ==================================================================
        # Strategy 2: exact_code
        # ==================================================================
        if strategy == "exact_code":
            raw_code_val: Any = None
            evidence = ""
            confidence = 0.0
            source = "text"

            use_source_directly = False
            source_conflict_note = ""
            has_title_conflict = False
            cross_check_title = bool((attr.get("parseConfig") or {}).get("crossCheckTitle", False))
            if source_val is not None:
                cand_src = str(source_val[0] if isinstance(source_val, list) else source_val).strip()
                is_identifier = str(attr.get("valueType") or "").strip().lower() == "identifier"
                has_title_conflict = bool(
                    is_identifier and cross_check_title and _has_title_identifier_conflict(cand_src, raw_item)
                )
                if not is_identifier:
                    use_source_directly = True
                elif _is_clean_exact_code(cand_src, attr) and not has_title_conflict:
                    use_source_directly = True
                else:
                    if has_title_conflict:
                        source_conflict_note = (
                            "\n注意：商品目录中的冲突编码字段已剔除，请直接从商品标题中提取真正属于本商品的纯净编码。"
                        )
                    else:
                        source_conflict_note = (
                            f"\n注意：源字段 {matched_field}={cand_src} 含非编码修饰文字或格式不规范，"
                            "请仅提取其中纯净的字母/数字核心编码主体（不含中文、引号或括号备注）；若无有效编号则返回 MISSING。"
                        )

            if use_source_directly:
                raw_code_val = source_val[0] if isinstance(source_val, list) else source_val
                evidence = f"源字段 {matched_field}: {raw_code_val}"
                confidence = 1.0
                source = "source_field"
            else:
                exact_input_text = clean_text
                distinct_from_attrs = [
                    str(x).strip()
                    for x in ((attr.get("parseConfig") or {}).get("distinctFromAttrs") or [])
                    if str(x).strip()
                ]
                forbidden_code_keys: set[str] = set()
                forbidden_raw_spans: list[str] = []
                for other_ac in distinct_from_attrs:
                    other_out = attributes_out.get(other_ac) or {}
                    for k_fld in ("normalizedValue", "rawValue"):
                        ov = other_out.get(k_fld)
                        if isinstance(ov, str) and ov.strip():
                            ok = normalize_alias_key(ov, strip_punctuation=True)
                            if ok:
                                forbidden_code_keys.add(ok)
                            if len(ov.strip()) >= 4:
                                forbidden_raw_spans.append(ov.strip())

                if has_title_conflict and matched_field:
                    mf_l = str(matched_field).strip()
                    mf_leaf = mf_l.split(".")[-1]
                    strip_prefixes = {f"{mf_l}:", f"{mf_l}：", f"{mf_leaf}:", f"{mf_leaf}："}
                    exact_input_text = "\n".join(
                        ln
                        for ln in exact_input_text.splitlines()
                        if not any(ln.strip().startswith(p) for p in strip_prefixes)
                    ).strip() or clean_text
                elif source_val is None and depth > 0 and distinct_from_attrs:
                    # Only strip sibling fields & mask resolved sibling codes when `distinctFromAttrs` is set
                    # (so secondary identifiers like caliber don't copy primary model_code, while primary
                    # model_code still retains brand/series context to avoid misreading a series name as a code).
                    own_fields = all_tree_source_fields.get(code, set())
                    other_fields: set[str] = set()
                    for ac_other, fset in all_tree_source_fields.items():
                        if ac_other != code:
                            other_fields.update(fset - own_fields)
                    if other_fields:
                        kept_exact: list[str] = []
                        for ln in exact_input_text.splitlines():
                            cpos = ln.find(":")
                            if cpos > 0 and ln[:cpos].strip() in other_fields:
                                continue
                            kept_exact.append(ln)
                        exact_input_text = "\n".join(kept_exact).strip() or clean_text
                    for sp in sorted(set(forbidden_raw_spans), key=len, reverse=True):
                        exact_input_text = re.sub(re.escape(sp), " ", exact_input_text, flags=re.IGNORECASE)

                sys_prompt = build_exact_code_system_prompt(attr)
                total_llm_calls += 1
                attr_llm_calls += 1
                res = await model_client.chat_completion(
                    static_system_prompt=sys_prompt,
                    user_content=f"【商品信息】\n{exact_input_text or '（空文本）'}{source_conflict_note}",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=False,
                    expect_json=True,
                )
                obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
                st = str(obj.get("status") or "MISSING").strip().upper()
                cand_code = obj.get("code") if "code" in obj else obj.get("rawValue")
                if st != "MISSING" and not is_placeholder_value(cand_code):
                    cleaned_code = _sanitize_exact_code_candidate(str(cand_code), attr)
                    cand_key = normalize_alias_key(cleaned_code, strip_punctuation=True) if cleaned_code else ""
                    if (
                        cleaned_code
                        and _is_clean_exact_code(cleaned_code, attr)
                        and (not forbidden_code_keys or cand_key not in forbidden_code_keys)
                    ):
                        raw_code_val = cleaned_code
                        evidence = str(obj.get("evidence") or cleaned_code).strip()
                        try:
                            confidence = round(max(0.0, min(1.0, float(obj.get("confidence", 0.92)))), 4)
                        except (TypeError, ValueError):
                            confidence = 0.92

            if raw_code_val is not None and not is_placeholder_value(raw_code_val):
                parsed_id, alias_key = _normalize_exact_code(attr, raw_code_val)
                attributes_out[code] = {
                    "code": code,
                    "label": attr["label"],
                    "valueType": attr.get("valueType", "identifier"),
                    "rawValue": parsed_id["rawValue"],
                    "normalizedValue": parsed_id["normalizedValue"],
                    "parsedValue": parsed_id["parsedValue"],
                    "evidence": evidence,
                    "confidence": confidence,
                    "source": source,
                    "status": parsed_id["status"],
                    "warning": parsed_id.get("warning"),
                }
            else:
                alias_key = ""
                attributes_out[code] = {
                    "code": code,
                    "label": attr["label"],
                    "valueType": attr.get("valueType", "identifier"),
                    "rawValue": None,
                    "normalizedValue": None,
                    "parsedValue": None,
                    "evidence": "",
                    "confidence": 0.0,
                    "source": source,
                    "status": "missing",
                    "warning": None,
                }

            # On-demand VLM image supplement (e.g. OCR product label / engraved serial code)
            if clean_images and _should_trigger_image(attr, attributes_out[code]):
                vlm_out, vlm_calls = await _run_single_attr_vlm(attr)
                attr_llm_calls += vlm_calls
                if vlm_out is not None:
                    image_supplemented = True
                    parsed_id, alias_key = _normalize_exact_code(attr, vlm_out["rawValue"])
                    attributes_out[code] = {
                        "code": code,
                        "label": attr["label"],
                        "valueType": attr.get("valueType", "identifier"),
                        "rawValue": parsed_id["rawValue"],
                        "normalizedValue": parsed_id["normalizedValue"],
                        "parsedValue": parsed_id["parsedValue"],
                        "evidence": vlm_out["evidence"],
                        "confidence": vlm_out["confidence"],
                        "source": "image",
                        "status": parsed_id["status"],
                        "warning": parsed_id.get("warning"),
                    }

            cur_attr = attributes_out[code]
            norm_code = str(cur_attr.get("normalizedValue") or "").strip()
            if cur_attr["status"] == "missing" or not norm_code or not alias_key:
                attr_traces[code] = {
                    "nodeId": node["id"],
                    "nodeName": node["name"],
                    "depth": depth,
                    "strategy": strategy,
                    "path": "missing",
                    "scopeKey": scope_key,
                    "groupId": None,
                    "groupCode": None,
                    "canonicalName": None,
                    "chunkCount": 0,
                    "candidateGroupCount": 0,
                    "tieBreakerCalled": False,
                    "autoAliasAdded": False,
                    "autoAliasTerm": None,
                    "sourceField": matched_field,
                    "imageSupplemented": image_supplemented,
                    "llmCalled": attr_llm_calls > 0,
                    "llmCallCount": attr_llm_calls,
                    "created": False,
                    "confidence": cur_attr["confidence"],
                    "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                }
                return []

            # Exact alias lookup -> hit increments hit_count, miss atomically creates group (NEVER fuzzy-merges!)
            hit = store.lookup_alias(profile_id, code, scope_key, alias_key, record_hit=True)
            if hit is not None:
                groups_out[code] = _format_group_summary(hit)
                resolved_group_ids = [hit["id"]]
                path = "dict_hit"
                created = False
                final_grp = hit
            else:
                grp, created = store.create_group_for_value_atomic(
                    profile_id=profile_id,
                    attr_code=code,
                    scope_key=scope_key,
                    raw_value=norm_code,
                    normalized_alias=alias_key,
                    canonical_name=norm_code,
                    status=new_status,
                    alias_source="auto_exact",
                )
                groups_out[code] = _format_group_summary(grp)
                resolved_group_ids = [grp["id"]]
                path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_hit"
                final_grp = grp

            attr_traces[code] = {
                "nodeId": node["id"],
                "nodeName": node["name"],
                "depth": depth,
                "strategy": strategy,
                "path": path,
                "scopeKey": scope_key,
                "groupId": final_grp["id"],
                "groupCode": final_grp["groupCode"],
                "canonicalName": final_grp["canonicalName"],
                "chunkCount": 0,
                "candidateGroupCount": 0,
                "tieBreakerCalled": False,
                "autoAliasAdded": False,
                "autoAliasTerm": None,
                "sourceField": matched_field,
                "imageSupplemented": image_supplemented,
                "llmCalled": attr_llm_calls > 0,
                "llmCallCount": attr_llm_calls,
                "created": created,
                "confidence": cur_attr["confidence"],
                "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
            }
            return resolved_group_ids

        # ==================================================================
        # Strategy 3: raw_only
        # ==================================================================
        raw_val: Any = None
        evidence = ""
        confidence = 0.0
        llm_status: str | None = None
        source = "text"

        if source_val is not None:
            if attr.get("multiValue") and isinstance(source_val, list):
                filtered_mv = _filter_raw_only_multivalue(source_val, attr)
                if filtered_mv:
                    raw_val = filtered_mv
                    evidence = f"源字段 {matched_field}: {filtered_mv}"
                    confidence = 1.0
                    source = "source_field"
            else:
                raw_val = source_val
                evidence = f"源字段 {matched_field}: {source_val}"
                confidence = 1.0
                source = "source_field"
        else:
            sys_prompt = build_raw_only_system_prompt(attr)
            total_llm_calls += 1
            attr_llm_calls += 1
            res = await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=f"【商品信息】\n{clean_text or '（空文本）'}",
                tier=model_tier,  # type: ignore[arg-type]
                thinking=False,
                expect_json=True,
            )
            obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
            st = str(obj.get("status") or "MISSING").strip().upper()
            cand_raw = obj.get("rawValue") if "rawValue" in obj else obj.get("value")
            evidence = str(obj.get("evidence") or "").strip()
            has_ev_key = "evidence" in obj
            if st != "MISSING" and cand_raw is not None and not (isinstance(cand_raw, str) and is_placeholder_value(cand_raw)):
                grounded_raw = True
                if has_ev_key and clean_text:
                    cand_str = ", ".join(str(x) for x in cand_raw) if isinstance(cand_raw, list) else str(cand_raw)
                    grounded_raw = is_evidence_grounded_in_text(evidence, clean_text) or is_evidence_grounded_in_text(cand_str, clean_text)
                if grounded_raw:
                    raw_val = cand_raw
                    llm_status = st.lower()
                    try:
                        confidence = round(max(0.0, min(1.0, float(obj.get("confidence", 0.9)))), 4)
                    except (TypeError, ValueError):
                        confidence = 0.9

        eff_raw = _recover_numeric_unit_from_evidence(attr, raw_val, evidence)
        parsed = parse_attribute_value(attr, eff_raw, llm_status=llm_status)
        attributes_out[code] = {
            "code": code,
            "label": attr["label"],
            "valueType": attr.get("valueType", "text"),
            "rawValue": parsed["rawValue"],
            "normalizedValue": parsed["normalizedValue"],
            "parsedValue": parsed["parsedValue"],
            "evidence": evidence,
            "confidence": confidence,
            "source": source,
            "status": parsed["status"],
            "warning": parsed.get("warning"),
        }

        if clean_images and _should_trigger_image(attr, attributes_out[code]):
            vlm_out, vlm_calls = await _run_single_attr_vlm(attr)
            attr_llm_calls += vlm_calls
            if vlm_out is not None:
                image_supplemented = True
                eff_vlm = _recover_numeric_unit_from_evidence(attr, vlm_out["rawValue"], vlm_out["evidence"])
                parsed_vlm = parse_attribute_value(attr, eff_vlm, llm_status=vlm_out.get("llmStatus"))
                if parsed_vlm["status"] != "missing":
                    attributes_out[code] = {
                        "code": code,
                        "label": attr["label"],
                        "valueType": attr.get("valueType", "text"),
                        "rawValue": parsed_vlm["rawValue"],
                        "normalizedValue": parsed_vlm["normalizedValue"],
                        "parsedValue": parsed_vlm["parsedValue"],
                        "evidence": vlm_out["evidence"],
                        "confidence": vlm_out["confidence"],
                        "source": "image",
                        "status": parsed_vlm["status"],
                        "warning": parsed_vlm.get("warning"),
                    }

        attr_traces[code] = {
            "nodeId": node["id"],
            "nodeName": node["name"],
            "depth": depth,
            "strategy": strategy,
            "path": "missing" if attributes_out[code]["status"] == "missing" else "raw_only",
            "scopeKey": "",
            "groupId": None,
            "groupCode": None,
            "canonicalName": None,
            "chunkCount": 0,
            "candidateGroupCount": 0,
            "tieBreakerCalled": False,
            "autoAliasAdded": False,
            "autoAliasTerm": None,
            "sourceField": matched_field,
            "imageSupplemented": image_supplemented,
            "llmCalled": attr_llm_calls > 0,
            "llmCallCount": attr_llm_calls,
            "created": False,
            "confidence": attributes_out[code]["confidence"],
            "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
        }
        return []

    async def _visit_node(
        node: dict[str, Any],
        depth: int,
        *,
        matched_via: str,
    ) -> None:
        if depth > max_depth:
            return
        if not node.get("enabled", True):
            return
        nid = str(node["id"])
        if nid in visited_node_ids:
            return
        visited_node_ids.add(nid)

        # Apply disabled_attr_codes declared on this child node (applies to strict ancestors < depth)
        node_disabled = set(node.get("disabledAttrCodes") or [])
        if node_disabled:
            for dcode in node_disabled:
                disabled_by_depth[dcode] = max(disabled_by_depth.get(dcode, -1), depth)
                existing_trace = attr_traces.get(dcode)
                if existing_trace is None or int(existing_trace.get("depth", -1)) < depth:
                    attributes_out.pop(dcode, None)
                    groups_out.pop(dcode, None)
                    if existing_trace is not None:
                        existing_trace["disabledByNodeId"] = nid

        matched_node_path.append(
            {
                "nodeId": nid,
                "nodeName": node["name"],
                "depth": depth,
                "routeAttrCode": node.get("routeAttrCode") or None,
                "routeGroupId": node.get("routeGroupId"),
                "routeCanonicalName": node.get("routeCanonicalName"),
                "matchedVia": matched_via,
            }
        )

        own_enabled_attrs = [a for a in (node.get("attributes") or []) if a.get("enabled", True)]
        ordered_attrs = _topo_sort_node_attributes(own_enabled_attrs)
        local_attr_codes = {str(a["code"]) for a in ordered_attrs}
        local_attr_by_code = {str(a["code"]): a for a in ordered_attrs}
        children = [c for c in (node.get("children") or []) if c.get("enabled", True)]
        executed_local_codes: set[str] = set()

        def _subtree_required_codes(sub_node: dict[str, Any]) -> set[str]:
            req: set[str] = set()
            for a in (sub_node.get("attributes") or []):
                if not a.get("enabled", True):
                    continue
                for sc in (a.get("scopeAttrCodes") or []):
                    if sc:
                        req.add(str(sc))
                legacy_sc = str((a.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
                if legacy_sc:
                    req.add(legacy_sc)
            for c in (sub_node.get("children") or []):
                if not c.get("enabled", True):
                    continue
                rc = str(c.get("routeAttrCode") or "").strip()
                if rc:
                    req.add(rc)
                req.update(_subtree_required_codes(c))
            return req

        def _expand_local_dependencies(codes: set[str]) -> set[str]:
            expanded = set(codes)
            queue = [c for c in codes if c in local_attr_by_code]
            while queue:
                cur = queue.pop()
                a = local_attr_by_code.get(cur)
                if not a:
                    continue
                deps = list(a.get("scopeAttrCodes") or [])
                legacy_sc = str((a.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
                if legacy_sc:
                    deps.append(legacy_sc)
                for dep in deps:
                    d = str(dep)
                    if d and d not in expanded:
                        expanded.add(d)
                        if d in local_attr_by_code:
                            queue.append(d)
            return expanded

        def _effective_group_ids_for_attr(attr_code: str) -> set[str]:
            grp_entry = groups_out.get(attr_code)
            raw_gids: list[str] = []
            if isinstance(grp_entry, dict) and grp_entry.get("groupId"):
                raw_gids.append(str(grp_entry["groupId"]))
            elif isinstance(grp_entry, list):
                for item_g in grp_entry:
                    if isinstance(item_g, dict) and item_g.get("groupId"):
                        raw_gids.append(str(item_g["groupId"]))
            eff: set[str] = set()
            for gid in raw_gids:
                red = store.resolve_group_redirect(gid)
                eff.add(red["id"] if red is not None else gid)
            return eff

        async def _enter_child(child: dict[str, Any], trigger_code: str, via_label: str) -> None:
            cid = str(child["id"])
            if cid in visited_node_ids:
                return
            if depth + 1 > max_depth:
                if trigger_code in attr_traces:
                    attr_traces[trigger_code]["depthLimitReached"] = True
                return
            # Pre-register this matched child's disabled & overridden attrs at depth+1 so we never
            # waste calls on ancestor attrs this child suppresses or overrides.
            for dcode in (child.get("disabledAttrCodes") or []):
                disabled_by_depth[str(dcode)] = max(disabled_by_depth.get(str(dcode), -1), depth + 1)
            for cattr in (child.get("attributes") or []):
                if cattr.get("enabled", True):
                    ccode = str(cattr["code"])
                    overridden_by_depth[ccode] = max(overridden_by_depth.get(ccode, -1), depth + 1)

            # Dependency-driven pre-execution: if any attribute or descendant route inside `child`
            # depends on a sibling attribute on this node (e.g. `brand`), run that sibling first!
            needed_codes = _expand_local_dependencies(_subtree_required_codes(child))
            for sib in ordered_attrs:
                scode = str(sib["code"])
                if scode in needed_codes and scode not in executed_local_codes:
                    await _run_local_attr(sib)

            await _visit_node(child, depth + 1, matched_via=via_label)

        async def _run_local_attr(attr: dict[str, Any]) -> None:
            code = str(attr["code"])
            if code in executed_local_codes:
                return
            # If a deeper matched descendant disabled or overrode this ancestor attribute, skip it!
            if disabled_by_depth.get(code, -1) > depth:
                return
            if overridden_by_depth.get(code, -1) > depth:
                return

            executed_local_codes.add(code)
            if depth > 0 and attr.get("overridesAncestor"):
                overridden_by_depth[code] = max(overridden_by_depth.get(code, -1), depth)

            resolved_gids = await _execute_attribute(attr, node, depth)
            if not resolved_gids or not children:
                return

            eff_gids: set[str] = set()
            for gid in resolved_gids:
                red = store.resolve_group_redirect(gid)
                eff_gids.add(red["id"] if red is not None else gid)

            for child in children:
                if child.get("routeAttrCode") != code:
                    continue
                child_route_gid = child.get("routeGroupId")
                if not child_route_gid:
                    continue
                child_red = store.resolve_group_redirect(child_route_gid)
                eff_child_gid = child_red["id"] if child_red is not None else child_route_gid
                if eff_child_gid in eff_gids:
                    via_label = str((attr_traces.get(code) or {}).get("path") or "matched")
                    await _enter_child(child, code, via_label)

        # First check children routed on an already-resolved ancestor attribute (not overridden locally)
        # so trees like L0(category, brand) -> L1(cat=箱包) -> L2(brand=爱马仕) drill down seamlessly.
        for child in children:
            r_code = str(child.get("routeAttrCode") or "")
            r_gid = child.get("routeGroupId")
            if not r_code or not r_gid or r_code in local_attr_codes:
                continue
            eff_ancestor_gids = _effective_group_ids_for_attr(r_code)
            if not eff_ancestor_gids:
                continue
            child_red = store.resolve_group_redirect(str(r_gid))
            eff_child_gid = child_red["id"] if child_red is not None else str(r_gid)
            if eff_child_gid in eff_ancestor_gids:
                via_label = str((attr_traces.get(r_code) or {}).get("path") or "matched")
                await _enter_child(child, r_code, via_label)

        if not children and len(ordered_attrs) > 1:
            # Leaf node optimization: execute independent sibling attributes concurrently in topological layers
            # while strictly preserving scopeAttrCodes dependency order (e.g. `brand` before `series`/`model_code`).
            remaining = list(ordered_attrs)
            leaf_sem = asyncio.Semaphore(max(1, int(chunk_concurrency) + 2))

            async def _run_leaf_bounded(a: dict[str, Any]) -> None:
                async with leaf_sem:
                    await _run_local_attr(a)

            while remaining:
                rem_codes = {str(a["code"]) for a in remaining}
                ready: list[dict[str, Any]] = []
                deferred: list[dict[str, Any]] = []
                for a in remaining:
                    deps = {str(c).strip() for c in (a.get("scopeAttrCodes") or []) if str(c).strip()}
                    leg_sc = str((a.get("groupingConfig") or {}).get("scopeAttrCode") or "").strip()
                    if leg_sc:
                        deps.add(leg_sc)
                    for da in ((a.get("parseConfig") or {}).get("distinctFromAttrs") or []):
                        ds = str(da or "").strip()
                        if ds:
                            deps.add(ds)
                    deps.discard(str(a["code"]))
                    if not (deps & rem_codes):
                        ready.append(a)
                    else:
                        deferred.append(a)
                if not ready:
                    # Cycle fallback: run sequentially
                    for a in remaining:
                        await _run_local_attr(a)
                    break
                await asyncio.gather(*(_run_leaf_bounded(a) for a in ready))
                remaining = deferred
        else:
            for attr in ordered_attrs:
                await _run_local_attr(attr)

    await _visit_node(root_node, 0, matched_via="root")

    total_latency_ms = round((time.perf_counter() - started_all) * 1000.0, 2)
    return {
        "matchedNodePath": matched_node_path,
        "attributes": attributes_out,
        "groups": groups_out,
        "discoveredAttributes": [],
        "trace": {
            "engine": "tree_v2",
            "matchedNodePath": matched_node_path,
            "step2Image": step2_image_trace,
            "step3Grouping": attr_traces,
            "attributes": attr_traces,
            "totalLlmCalls": total_llm_calls,
            "totalLatencyMs": total_latency_ms,
        },
    }
