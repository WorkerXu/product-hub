"""Product Hub Attribute Engine v3 — Concurrent Two-Phase, Order-Invariant, Multi-Channel Architecture.

Key Architectural Invariants (100% category-agnostic, driven purely by declarative profile schema):
1. Item-Local Grounded Extraction (Stage 1):
   - L0/Branch routing separates sale-object relation (`whole_product` vs `part_or_accessory` vs `other`)
     from anchor matching, with concurrent heterogeneous voting and visual escalation on ambiguity.
   - Single-pass joint attribute extraction extracts all active attributes of a tree node in ONE
     Guided-JSON call with verbatim `span`, explicit modifier sink `dropped`, and clean `value`/`components`.
   - CPU deterministic auditor verifies verbatim span grounding, numeric/unit conversion, identifier
     formatting, and archetype leakage guards (e.g., blocking identifier codes in taxonomic slots).
2. ROI-Grounded 3-Way Visual Supplementation (Stage 2):
   - Triggered ONLY when text lacks a visual-enabled attribute.
   - CPU Pillow sharpness/resolution pre-gate -> Native VLM bounding-box grounding -> Native-resolution
     ROI cropping + Gray-World white balance -> Dual-View Raw vs White-Balanced + Heterogeneous 2nd VLM
     voting with strict open-exit abstention on lighting flips, occlusion, small ROIs, or disagreement.
3. Order-Invariant Corpus-Level Canonicalization (Stage 3):
   - Completely decoupled from item arrival order: collects unique extracted values U_a sorted by UTF-8.
   - Dispatches cleanly by 6 declarative archetypes (`route`, `measure`, `code`, `taxonomic`, `composite`, `entity`):
     * `measure` / `code`: 100% deterministic CPU canonicalization (0 LLM calls).
     * `taxonomic` / `composite`: Dual-view context-free Facet Frame decomposition (CN + EN reversed keys),
       hard `single` vs `multi` Arity Must-Not-Link barriers, forward/reverse whole-table pivot consolidation,
       rationale-free Bidirectional Adversarial Falsification Critic, and constrained deterministic clustering.
     * `entity`: Corpus ground-truth evidence mining (intra-item bilingual pairs + cross-item model_code pivots)
       + parent-scoped Bidirectional Contrastive Slate (L <-> C) + independent knowledge verification critic.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
import hashlib
import json
import logging
import os
import re
import time
from typing import Any
import unicodedata

import httpx

from product_intel.extractor import compute_content_hash
from product_intel.image_prep import (
    apply_gray_world_white_balance,
    compute_sharpness_score,
    crop_normalized_bbox,
    decode_rgb_image,
    encode_pil_image,
    load_image_bytes,
)
from product_intel.model_client import ModelClient, ModelClientError, ModelReplayMissError
from product_intel.parsers import normalize_alias_key, parse_attribute_value
from product_intel.replay_bundle import ReplayError
from product_intel.store import ProductIntelStore

logger = logging.getLogger(__name__)

ENV_INCLUDE_TIMING_MS = "PRODUCT_INTEL_INCLUDE_TIMING_MS"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")
_CODE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{1,48}$")
_MULTI_SEP_RE = re.compile(r"[\s,，、;；/|]+")
_BILINGUAL_SPLIT_RE = re.compile(r"\s*[/|｜()（）【】\[\]]+\s*")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")

# Universal non-domain unknown sentinel tokens (genuinely absent/uninformative)
_UNKNOWN_TOKENS = frozenset({
    "", "null", "none", "n/a", "na", "unknown", "uncertain", "occluded",
    "unreadable", "未知", "不确定", "无法判断", "看不清", "遮挡", "无", "暂无", "-", "--", "—", "?",
})
# Explicit open-bucket tokens indicating positive non-standard value (must NOT trigger visual forcing)
_EXPLICIT_OTHER_TOKENS = frozenset({
    "other", "其他", "其它", "异形", "其他形状", "其它形状", "其他材质", "其它材质", "其他颜色", "其它颜色",
})


def _nfkc_clean(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(val))).strip()


def _is_unknown_sentinel(val: Any) -> bool:
    s = _nfkc_clean(val).casefold()
    return s in _UNKNOWN_TOKENS


def _is_explicit_other_token(val: Any) -> bool:
    s = _nfkc_clean(val).casefold()
    return s in _EXPLICIT_OTHER_TOKENS


def _cjk_char_len(text: str) -> int:
    return len(_CJK_RE.findall(text or ""))


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ""))


def _has_latin(text: str) -> bool:
    return bool(_LATIN_RE.search(text or ""))


def _script_kind(text: str) -> str:
    cjk = _has_cjk(text)
    lat = _has_latin(text)
    if cjk and lat:
        return "mixed"
    if cjk:
        return "cjk"
    if lat:
        return "latin"
    return "other"


def resolve_archetype(attr: dict[str, Any], *, is_route_attr: bool = False) -> str:
    """Resolve one of 6 universal declarative archetypes for an attribute."""
    if is_route_attr:
        return "route"
    gcfg = attr.get("groupingConfig") or {}
    explicit = str(gcfg.get("archetype") or "").strip().lower()
    if explicit in ("route", "measure", "code", "taxonomic", "composite", "entity"):
        return explicit
    vtype = str(attr.get("valueType") or "text").strip().lower()
    if vtype == "numeric":
        return "measure"
    if vtype == "identifier":
        return "code"
    if vtype == "composite":
        return "composite"
    if attr.get("scopeAttrCodes"):
        return "entity"
    return "taxonomic"


def _flatten_product_text(text: str, raw_item: dict[str, Any] | None) -> str:
    """Build deterministic compact product text preserving KV field labels when raw_item is present."""
    parts: list[str] = []
    if isinstance(raw_item, dict):
        for k in sorted(raw_item.keys(), key=lambda x: str(x)):
            v = raw_item.get(k)
            if v is None:
                continue
            if isinstance(v, (list, dict)):
                s = _nfkc_clean(json.dumps(v, ensure_ascii=False))
            else:
                s = _nfkc_clean(v)
            if not s or s.startswith(("http://", "https://", "data:image/")):
                continue
            if len(s) > 400:
                s = s[:400]
            parts.append(f"[{k}] {s}")
    clean_text = _nfkc_clean(text)
    if clean_text:
        if not parts:
            parts.append(clean_text[:2400])
        elif len("\n".join(parts)) < 80:
            parts.append(f"[text] {clean_text[:1800]}")
    joined = "\n".join(parts)
    return joined[:2600]


def _normalize_for_substring(s: str) -> str:
    return _NON_ALNUM_RE.sub("", unicodedata.normalize("NFKC", str(s or "")).casefold())


def _verify_span_in_source(span: str, source_text: str, raw_item: dict[str, Any] | None) -> bool:
    """Verify extracted verbatim span is grounded in the normalized source text (0 hallucination)."""
    clean_span = _nfkc_clean(span)
    if not clean_span:
        return False
    norm_span = _normalize_for_substring(clean_span)
    if not norm_span:
        return False

    haystack_parts = [source_text]
    if isinstance(raw_item, dict):
        for v in raw_item.values():
            if v is not None and not isinstance(v, (bytes, bytearray)):
                haystack_parts.append(str(v))
    norm_haystack = _normalize_for_substring(" ".join(haystack_parts))
    if norm_span in norm_haystack:
        return True

    # Allow multi-part spans separated by / or space if every meaningful token is grounded
    tokens = [t for t in _MULTI_SEP_RE.split(clean_span) if len(_normalize_for_substring(t)) >= 2]
    if len(tokens) >= 2:
        matched = sum(1 for t in tokens if _normalize_for_substring(t) in norm_haystack)
        if matched == len(tokens):
            return True
    return False


_QUOTE_CHARS = "「」『』《》【】\"'“”‘’"
_TRAILING_OPEN_PAREN_RE = re.compile(r"\s*[\(（\[【][^\)）\]】]*$")
_TRAILING_BALANCED_PAREN_RE = re.compile(r"\s*[\(（][^\)）]{1,40}[\)）]\s*$")


def _clean_code_value(val: str, parse_cfg: dict[str, Any]) -> str | None:
    """Deterministic prefix-stripping, parenthesis hygiene & identifier validation for `code` archetype."""
    s = _nfkc_clean(val)
    if not s or _is_unknown_sentinel(s):
        return None
    # Strip trailing parenthetical variant descriptors or truncated unmatched open-paren fragments
    s = _TRAILING_BALANCED_PAREN_RE.sub("", s).strip()
    s = _TRAILING_OPEN_PAREN_RE.sub("", s).strip()
    prefixes = parse_cfg.get("stripPrefixes") or []
    if isinstance(prefixes, list):
        changed = True
        while changed:
            changed = False
            for pfx in sorted([str(p).strip() for p in prefixes if str(p).strip()], key=len, reverse=True):
                if s.casefold().startswith(pfx.casefold()):
                    rem = s[len(pfx):].lstrip(" :：.-_")
                    if rem:
                        s = rem
                        changed = True
                        break
    s = s.strip(" ,，;；。()（）[]【】" + _QUOTE_CHARS)
    if not s:
        return None
    min_len = int(parse_cfg.get("minLen") or 2)
    if len(s) < min_len:
        return None
    # Block CJK descriptive phrases and pure English words from leaking into alphanumeric identifier slots
    if parse_cfg.get("rejectCjk", True) and _has_cjk(s):
        return None
    if parse_cfg.get("requireDigit", True) and not _DIGIT_RE.search(s):
        return None
    if not _DIGIT_RE.search(s) and not _LATIN_RE.search(s):
        return None
    if parse_cfg.get("uppercase", True) and not _has_cjk(s):
        s = s.upper()
    return s


def _strip_entity_suffixes(val: str, suffixes: list[str]) -> str:
    s = _nfkc_clean(val)
    if not s:
        return ""
    orig_cjk = _cjk_char_len(s)
    changed = True
    while changed:
        changed = False
        for sfx in sorted([str(x).strip() for x in suffixes if str(x).strip()], key=len, reverse=True):
            if len(s) > len(sfx) and s.casefold().endswith(sfx.casefold()):
                cand = s[: -len(sfx)].strip(" -_·/()（）" + _QUOTE_CHARS)
                if not cand:
                    continue
                # Minimum lexical mass guard: never strip a >=2-char CJK token down to a 1-char bound fragment!
                if orig_cjk >= 2 and not _has_latin(cand) and _cjk_char_len(cand) < 2:
                    continue
                if len(cand) < 2:
                    continue
                s = cand
                changed = True
                break
    return s


def _apply_declarative_parse_cleaners(
    val: str,
    parse_cfg: dict[str, Any],
    gcfg: dict[str, Any],
    *,
    parent_prefixes: list[str] | None = None,
) -> str:
    """Honor ALL declarative parseConfig / groupingConfig cleaning directives cleanly."""
    s = _nfkc_clean(val)
    if not s:
        return ""
    if parse_cfg.get("stripQuotes"):
        s = s.strip(_QUOTE_CHARS + " ").strip()
    # Combine suffixes declared in either parseConfig or groupingConfig
    all_suffixes: list[str] = []
    for src in (parse_cfg.get("stripSuffixes"), gcfg.get("stripSuffixes")):
        if isinstance(src, list):
            all_suffixes.extend(str(x).strip() for x in src if str(x).strip())
    if all_suffixes:
        s = _strip_entity_suffixes(s, all_suffixes)
    if parse_cfg.get("stripQuotes"):
        s = s.strip(_QUOTE_CHARS + " ").strip()
    if parse_cfg.get("stripParentAttrPrefix") and parent_prefixes:
        for pfx in sorted({p.strip() for p in parent_prefixes if p and p.strip()}, key=len, reverse=True):
            if len(s) > len(pfx) and s.casefold().startswith(pfx.casefold()):
                rem = s[len(pfx):].lstrip(" -_·/()（）" + _QUOTE_CHARS).strip()
                if len(rem) >= 2:
                    s = rem
                    break
    return s


def _extract_bilingual_pair_from_text(text: str) -> tuple[str, str] | None:
    """Detect explicit intra-field bilingual apposition like 'BrandX/品牌甲' or '系列甲 Line A'."""
    s = _nfkc_clean(text)
    if not (_has_cjk(s) and _has_latin(s)):
        return None
    # Split on slash/paren first
    parts = [p.strip(" -_·") for p in _BILINGUAL_SPLIT_RE.split(s) if p.strip(" -_·")]
    if len(parts) == 2:
        p0, p1 = parts[0], parts[1]
        if _script_kind(p0) == "latin" and _script_kind(p1) == "cjk":
            return (p0, p1)
        if _script_kind(p0) == "cjk" and _script_kind(p1) == "latin":
            return (p1, p0)
    # Contiguous CJK + Latin blocks (e.g. "品牌甲 BrandX")
    m1 = re.match(r"^([\u4e00-\u9fff·]{2,16})\s+([A-Za-z][A-Za-z0-9 &'’.\-]{1,32})$", s)
    if m1:
        return (m1.group(2).strip(), m1.group(1).strip())
    m2 = re.match(r"^([A-Za-z][A-Za-z0-9 &'’.\-]{1,32})\s+([\u4e00-\u9fff·]{2,16})$", s)
    if m2:
        return (m2.group(1).strip(), m2.group(2).strip())
    return None


def _split_multi_values(raw_vals: list[str], parse_cfg: dict[str, Any]) -> list[str]:
    delims = parse_cfg.get("splitDelimiters")
    if isinstance(delims, list) and delims:
        pat = "|".join(re.escape(str(d)) for d in delims if str(d))
        regex = re.compile(rf"\s*(?:{pat})\s*")
    else:
        regex = re.compile(r"\s*[,，、;；/|｜]\s*")
    out: list[str] = []
    seen: set[str] = set()
    for rv in raw_vals:
        for tok in regex.split(_nfkc_clean(rv)):
            clean = tok.strip(" .。:：")
            if not clean or _is_unknown_sentinel(clean):
                continue
            k = normalize_alias_key(clean, strip_punctuation=True)
            if k and k not in seen:
                seen.add(k)
                out.append(clean)
    return out


# ==============================================================================
# Stage 1: L0 / Branch Route Classifier + 1-Pass Joint Attribute Extractor
# ==============================================================================


def _build_route_system_prompt(node: dict[str, Any], route_attr: dict[str, Any], anchors: list[dict[str, Any]]) -> str:
    anchor_lines = []
    for a in anchors:
        desc = _nfkc_clean(a.get("description") or a.get("nodeName") or "")
        line = f'- "{a["canonicalName"]}"' + (f": {desc}" if desc else "")
        anchor_lines.append(line)
    hint = _nfkc_clean(route_attr.get("extractionHint") or route_attr.get("description") or "")
    return (
        "You are a strict e-commerce product category router.\n"
        "Identify the PRIMARY item being offered for sale in the listing.\n"
        "Declared route anchors:\n"
        + "\n".join(anchor_lines)
        + ("\nAdditional rule: " + hint if hint else "")
        + "\n\nCRITICAL RULES:\n"
        "1. Identify the ACTUAL physical deliverable the buyer receives (`saleObject`) and classify `relation` objectively:\n"
        "   - `whole_product`: the primary offered deliverable is a complete item belonging to a declared route anchor (parenthetical or trailing notes describing an attached component on a complete product listing with full specs remain `whole_product`).\n"
        "   - `part_or_accessory`: the primary deliverable is a standalone replacement part, accessory, storage box/case/container holding the target item, tool, or empty packaging (e.g., compatibility clauses like '适配X' / 'for X', or containers/cases named after the target).\n"
        "   - `other`: the primary deliverable is a complete item of an unrelated category (including bags, wallets, shoes, or jewelry whose collection/series name mentions an anchor category).\n"
        "2. Set `saleObject` to a concise 2-6 character generic category noun for the primary product (e.g. 电子产品, 服饰, 箱包, 配饰, 替换配件) — NEVER copy the brand name, model code, or full listing title.\n"
        "3. Set `matchedAnchor` to the exact anchor name ONLY if `relation == \"whole_product\"` AND the primary item belongs to that anchor; otherwise set `matchedAnchor` to null.\n"
        "4. Do NOT guess anchor solely from a brand name (brands sell multiple categories).\n"
        "Return strict JSON only: "
        '{"saleObject": "...", "relation": "whole_product|part_or_accessory|other", "matchedAnchor": "<exact anchor or null>", "confidence": "high|medium|low"}'
    )


def _route_json_schema(anchor_names: list[str]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "route_classification",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "saleObject": {"type": "string"},
                    "relation": {"type": "string", "enum": ["whole_product", "part_or_accessory", "other"]},
                    "matchedAnchor": {"anyOf": [{"type": "string", "enum": anchor_names}, {"type": "null"}]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": ["saleObject", "relation", "matchedAnchor", "confidence"],
                "additionalProperties": False,
            },
        },
    }


def _parse_route_decision(parsed: Any, anchor_key_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        return {"saleObject": "", "relation": "other", "matchedAnchor": None, "anchorObj": None, "confidence": "low"}
    sale_obj = _nfkc_clean(parsed.get("saleObject") or "")
    relation = str(parsed.get("relation") or "other").strip().lower()
    if relation not in ("whole_product", "part_or_accessory", "other"):
        relation = "other"
    conf = str(parsed.get("confidence") or "medium").strip().lower()
    if conf not in ("high", "medium", "low"):
        conf = "medium"
    raw_anchor = _nfkc_clean(parsed.get("matchedAnchor") or "")
    anchor_obj = None
    if relation == "whole_product" and raw_anchor and not _is_unknown_sentinel(raw_anchor):
        anchor_obj = anchor_key_map.get(normalize_alias_key(raw_anchor, strip_punctuation=True))
    return {
        "saleObject": sale_obj,
        "relation": relation,
        "matchedAnchor": anchor_obj["canonicalName"] if anchor_obj else None,
        "anchorObj": anchor_obj,
        "confidence": conf,
    }


async def _classify_route_node_v3(
    *,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore,
    sem_secondary: asyncio.Semaphore,
    node: dict[str, Any],
    route_attr: dict[str, Any],
    anchors: list[dict[str, Any]],
    anchor_child_spec_hints: dict[str, set[str]],
    product_text: str,
    raw_item: dict[str, Any] | None,
    images: list[str],
    http_client: httpx.AsyncClient,
    image_budget: dict[str, Any],
    use_secondary: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], int]:
    """3-Way L0/Branch route classifier (Primary + concurrent Secondary + CPU structured spec evidence + visual escalation)."""
    anchor_names = [a["canonicalName"] for a in anchors]
    anchor_key_map = {normalize_alias_key(a["canonicalName"], strip_punctuation=True): a for a in anchors}
    sys_prompt = _build_route_system_prompt(node, route_attr, anchors)
    schema = _route_json_schema(anchor_names)
    user_msg = f"Product listing:\n{product_text}"
    llm_calls = 0

    # Path 3 (CPU structured evidence): explicit category field + populated child-branch spec field count
    cpu_hint_val = ""
    cpu_anchor_match: str | None = None
    hints = route_attr.get("sourceFieldHints") or []
    if isinstance(raw_item, dict) and hints:
        for h in hints:
            v = _nfkc_clean(raw_item.get(h))
            if v:
                cpu_hint_val = v
                vnk = normalize_alias_key(v, strip_punctuation=True)
                if vnk in anchor_key_map:
                    cpu_anchor_match = anchor_key_map[vnk]["canonicalName"]
                break

    child_spec_hits: dict[str, int] = {}
    if isinstance(raw_item, dict):
        for aname, field_set in anchor_child_spec_hints.items():
            hits = sum(
                1 for fk in field_set
                if raw_item.get(fk) is not None
                and _nfkc_clean(raw_item.get(fk))
                and not _is_unknown_sentinel(raw_item.get(fk))
            )
            if hits > 0:
                child_spec_hits[aname] = hits
    max_child_spec_hits = max(child_spec_hits.values(), default=0)

    async def _call_tier(tier: str) -> dict[str, Any]:
        nonlocal llm_calls
        target_sem = sem_secondary if tier == "secondary" else sem_primary
        async with target_sem:
            llm_calls += 1
            res = await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=user_msg,
                tier="advanced" if tier == "secondary" else "default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=160,
                response_format=schema,
                temperature_override=0.0,
            )
            return _parse_route_decision(res.parsedJson, anchor_key_map)

    if use_secondary and model_client.has_secondary_model():
        p1, p2 = await asyncio.gather(
            _call_tier("primary"),
            _call_tier("secondary"),
            return_exceptions=True,
        )
        for p_res in (p1, p2):
            if isinstance(p_res, ModelReplayMissError):
                raise p_res
        d2 = p2 if isinstance(p2, dict) else None
        if isinstance(p1, dict):
            d1 = p1
        elif d2 is not None:
            # Primary errored, secondary returned a valid structured decision
            d1 = d2
            d2 = None
        else:
            # Strict Fail-Closed Rule: upstream model errors NEVER masquerade as valid `other` classifications!
            err_msg = str(p1) if isinstance(p1, Exception) else "Invalid primary route output"
            return (
                {
                    "saleObject": "",
                    "relation": "error",
                    "matchedAnchor": None,
                    "anchorObj": None,
                    "confidence": "low",
                    "routeError": err_msg,
                },
                {
                    "primary": {"error": err_msg},
                    "secondary": {"error": str(p2)} if isinstance(p2, Exception) else None,
                    "cpuFieldHint": cpu_hint_val or None,
                    "cpuAnchorMatch": cpu_anchor_match,
                    "childSpecHits": child_spec_hits,
                    "disagreed": False,
                    "cpuContradictsReject": False,
                    "visualEscalated": False,
                    "visualDecision": None,
                    "final": {"relation": "error", "matchedAnchor": None, "routeError": err_msg},
                },
                llm_calls,
            )
    else:
        try:
            d1 = await _call_tier("primary")
        except Exception as exc:
            err_msg = str(exc)
            return (
                {
                    "saleObject": "",
                    "relation": "error",
                    "matchedAnchor": None,
                    "anchorObj": None,
                    "confidence": "low",
                    "routeError": err_msg,
                },
                {
                    "primary": {"error": err_msg},
                    "secondary": None,
                    "cpuFieldHint": cpu_hint_val or None,
                    "cpuAnchorMatch": cpu_anchor_match,
                    "childSpecHits": child_spec_hits,
                    "disagreed": False,
                    "cpuContradictsReject": False,
                    "visualEscalated": False,
                    "visualDecision": None,
                    "final": {"relation": "error", "matchedAnchor": None, "routeError": err_msg},
                },
                llm_calls,
            )
        d2 = None

    # Compare BOTH matchedAnchor AND relation across heterogeneous models
    disagree = d2 is not None and (
        d1["matchedAnchor"] != d2["matchedAnchor"]
        or d1["relation"] != d2["relation"]
    )
    # Escalate to visual check objectively on disagreement, low confidence, accessory boundary, or CPU contradiction
    cpu_contradicts_reject = (
        d1["matchedAnchor"] is None
        and (cpu_anchor_match is not None or max_child_spec_hits >= 2)
    )
    need_visual = bool(
        images
        and str(route_attr.get("imagePolicy") or "never") in ("on_missing", "on_ambiguous", "always")
        and (
            disagree
            or d1["confidence"] != "high"
            or d1["relation"] == "part_or_accessory"
            or cpu_contradicts_reject
            or (d1["matchedAnchor"] is None and not d1["saleObject"])
        )
    )

    final_dec = d1
    visual_dec = None
    if need_visual:
        try:
            raw_bytes = await load_image_bytes(images[0], http_client=http_client, timeout=15.0)
            rgb = decode_rgb_image(raw_bytes)
            prep = encode_pil_image(
                rgb,
                max_pixels=int(image_budget.get("standardMaxPixels", 256 * 28 * 28)),
                output_format="JPEG",
                jpeg_quality=88,
            )
            async with sem_primary:
                llm_calls += 1
                vres = await model_client.chat_completion(
                    static_system_prompt=sys_prompt
                    + "\nInspect BOTH the listing text and the product image objectively. Confirm whether the PRIMARY offered item is a complete whole product matching an anchor (`whole_product`), a standalone part/accessory/storage box/case (`part_or_accessory`), or another category (`other`). Never force standalone parts, containers, or unrelated products into `whole_product`.",
                    user_content=[
                        {"type": "image_url", "image_url": {"url": prep.dataUrl}},
                        {"type": "text", "text": user_msg},
                    ],
                    tier="default",
                    thinking=False,
                    expect_json=True,
                    max_completion_tokens_override=160,
                    response_format=schema,
                    temperature_override=0.0,
                )
            visual_dec = _parse_route_decision(vres.parsedJson, anchor_key_map)
            final_dec = visual_dec
        except (ReplayError, ModelReplayMissError):
            raise
        except Exception as exc:
            visual_dec = {"error": str(exc)}

    trace = {
        "primary": {k: v for k, v in d1.items() if k != "anchorObj"},
        "secondary": ({k: v for k, v in d2.items() if k != "anchorObj"} if isinstance(d2, dict) else None),
        "cpuFieldHint": cpu_hint_val or None,
        "cpuAnchorMatch": cpu_anchor_match,
        "childSpecHits": child_spec_hits,
        "disagreed": disagree,
        "cpuContradictsReject": cpu_contradicts_reject,
        "visualEscalated": bool(visual_dec is not None),
        "visualDecision": ({k: v for k, v in visual_dec.items() if k != "anchorObj"} if isinstance(visual_dec, dict) else None),
        "final": {k: v for k, v in final_dec.items() if k != "anchorObj"},
    }
    return final_dec, trace, llm_calls


def _build_joint_extract_system_prompt(attrs: list[dict[str, Any]]) -> str:
    """Compile static, prefix-cacheable system prompt for 1-pass joint multi-attribute extraction."""
    slot_lines: list[str] = []
    for attr in attrs:
        code = attr["code"]
        label = attr.get("label") or code
        arch = resolve_archetype(attr)
        gcfg = attr.get("groupingConfig") or {}
        desc = _nfkc_clean(attr.get("description") or "")
        hint = _nfkc_clean(attr.get("extractionHint") or "")
        exclude = gcfg.get("excludeFacets") or []
        source_hints = attr.get("sourceFieldHints") or []

        meta_bits = [f"type={arch}"]
        if attr.get("multiValue"):
            meta_bits.append("multi=true (output list in `values`)")
        if arch == "composite":
            meta_bits.append("composite=true (put base substances in `components` list; NEVER drop a second base material in two-tone/hybrid items)")
        if exclude:
            meta_bits.append("drop_modifiers=" + ",".join(str(x) for x in exclude))
        if source_hints:
            meta_bits.append("prefer_fields=" + ",".join(str(x) for x in source_hints))
        if desc:
            meta_bits.append(f"desc={desc}")
        if hint:
            meta_bits.append(f"rule={hint}")
        slot_lines.append(f"- `{code}` ({label}): " + " | ".join(meta_bits))

    return (
        "You are a precision e-commerce structured attribute extractor.\n"
        "Extract ONLY attributes explicitly supported by the listing text. NEVER guess or invent missing facts.\n"
        "STRICT RULES:\n"
        "1. For every slot, ALWAYS output `span` (exact verbatim substring copied from the listing, or \"\" if missing), "
        "`dropped` (non-target modifiers/noise/prefixes removed from `span`, or \"\"), and the clean core `value` (or `values` for multi-value slots).\n"
        "2. Sibling Disentanglement: If a string mixes two attributes (e.g. type + code, color + material), split cleanly into their respective slots with ZERO cross-slot leakage.\n"
        "3. Modifier Sink & Subtype Fidelity: Put ONLY orthogonal modifiers listed in `drop_modifiers` (such as gem-setting decoration, coating, marketing adjectives, or part nouns) into `dropped` — NEVER drop the entire core value when a structured field attaches a decoration to a valid base substance (extract the base substance into `value` and put the decoration into `dropped`). NEVER drop intrinsic subtype qualifiers (such as specific color/alloy/species subtypes) into an underspecified generic parent.\n"
        "4. Composite Preservation: For `composite` slots, if TWO or more peer base substances are combined (e.g. dual-material / two-tone composite), list ALL base substances in `components` and preserve the composite meaning in `value` (never collapse a two-material composite into only one substance).\n"
        "5. Semantic Hygiene: If an attribute is NOT mentioned, or a raw source field contains a null placeholder (`暂无`/`未知`/`-`) or an obviously wrong-domain value (e.g. a color word inside a geometric shape field), set `span`=\"\", `dropped`=\"\", `value`=null (or `values`=[]). If a structured field explicitly says `其他`/`其它`/`异形`, set `span`=\"其他\" and `value`=null so downstream visual fallback preserves the explicit non-standard label.\n"
        "6. Prefer concise standard Chinese wording when the text provides Chinese (or bilingual Chinese+English); keep exact original alphanumeric codes for identifiers.\n\n"
        "Target attribute slots:\n"
        + "\n".join(slot_lines)
        + "\n\nReturn strict JSON mapping every attribute code to its slot object."
    )


def _build_joint_extract_json_schema(attrs: list[dict[str, Any]]) -> dict[str, Any]:
    props: dict[str, Any] = {}
    req: list[str] = []
    for attr in attrs:
        code = attr["code"]
        arch = resolve_archetype(attr)
        req.append(code)
        if attr.get("multiValue"):
            props[code] = {
                "type": "object",
                "properties": {
                    "span": {"type": "string"},
                    "dropped": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["span", "dropped", "values"],
                "additionalProperties": False,
            }
        elif arch == "composite":
            props[code] = {
                "type": "object",
                "properties": {
                    "span": {"type": "string"},
                    "dropped": {"type": "string"},
                    "value": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "components": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["span", "dropped", "value", "components"],
                "additionalProperties": False,
            }
        else:
            props[code] = {
                "type": "object",
                "properties": {
                    "span": {"type": "string"},
                    "dropped": {"type": "string"},
                    "value": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["span", "dropped", "value"],
                "additionalProperties": False,
            }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "joint_attribute_extraction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": props,
                "required": req,
                "additionalProperties": False,
            },
        },
    }


def _audit_extracted_slots(
    raw_slots: Any,
    attrs: list[dict[str, Any]],
    product_text: str,
    raw_item: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Deterministic CPU Path 3 auditor: verbatim span grounding + archetype/type/leakage validation."""
    audited: dict[str, dict[str, Any]] = {}
    audit_warnings: list[dict[str, Any]] = []
    slot_map = raw_slots if isinstance(raw_slots, dict) else {}

    for attr in attrs:
        code = attr["code"]
        arch = resolve_archetype(attr)
        parse_cfg = attr.get("parseConfig") or {}
        gcfg = attr.get("groupingConfig") or {}
        entry = slot_map.get(code)
        if not isinstance(entry, dict):
            audited[code] = {"status": "missing", "value": None, "values": [], "span": "", "dropped": "", "components": [], "source": "none"}
            continue

        span = _nfkc_clean(entry.get("span") or "")
        dropped = _nfkc_clean(entry.get("dropped") or "")

        if attr.get("multiValue"):
            raw_list = entry.get("values") if isinstance(entry.get("values"), list) else []
            vals = _split_multi_values([str(x) for x in raw_list if x is not None], parse_cfg)
            if not vals:
                audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "none"}
                continue
            # Grounding check: verify span or at least half of items are grounded
            span_ok = _verify_span_in_source(span, product_text, raw_item) if span else False
            if not span_ok:
                grounded_vals = [v for v in vals if _verify_span_in_source(v, product_text, raw_item)]
                if grounded_vals:
                    vals = grounded_vals
                else:
                    audit_warnings.append({"attr": code, "reason": "ungrounded_multi_span", "span": span, "values": vals})
                    audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_ungrounded"}
                    continue
            audited[code] = {
                "status": "ok",
                "value": vals,
                "values": vals,
                "span": span,
                "dropped": dropped,
                "components": [],
                "source": "text",
            }
            continue

        raw_val = _nfkc_clean(entry.get("value"))
        raw_comps = [
            _nfkc_clean(c)
            for c in (entry.get("components") or [])
            if _nfkc_clean(c) and not _is_unknown_sentinel(c)
        ] if isinstance(entry.get("components"), list) else []

        if not raw_val or _is_unknown_sentinel(raw_val) or _is_explicit_other_token(raw_val):
            is_exp_other = _is_explicit_other_token(raw_val) or _is_explicit_other_token(span)
            audited[code] = {
                "status": "explicit_other" if is_exp_other else "missing",
                "value": None,
                "values": [],
                "span": span,
                "dropped": dropped,
                "components": [],
                "source": "explicit_other" if is_exp_other else "none",
            }
            continue

        # Verbatim span grounding check (relaxed for translated/normalized values if span itself is grounded)
        span_grounded = _verify_span_in_source(span, product_text, raw_item) if span else False
        val_grounded = _verify_span_in_source(raw_val, product_text, raw_item)
        if not span_grounded and not val_grounded:
            audit_warnings.append({"attr": code, "reason": "ungrounded_span", "span": span, "value": raw_val})
            audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_ungrounded"}
            continue

        # Archetype-specific deterministic type guards
        if arch == "measure":
            measure_def = {**attr, "valueType": "numeric", "multiValue": False}
            parsed = parse_attribute_value(measure_def, raw_val)
            if parsed.get("status") not in ("ok", "unit_suspect") or not parsed.get("normalizedValue"):
                # Try parsing from span directly as deterministic fallback
                parsed_span = parse_attribute_value(measure_def, span) if span else None
                if parsed_span and parsed_span.get("status") in ("ok", "unit_suspect") and parsed_span.get("normalizedValue"):
                    parsed = parsed_span
                else:
                    audit_warnings.append({"attr": code, "reason": "measure_parse_failed", "value": raw_val, "span": span})
                    audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_measure"}
                    continue
            audited[code] = {
                "status": parsed["status"],
                "value": parsed["normalizedValue"],
                "parsedValue": parsed.get("parsedValue"),
                "values": [parsed["normalizedValue"]],
                "span": span,
                "dropped": dropped,
                "components": [],
                "source": "text",
            }
            continue

        if arch == "code":
            cleaned_code = _clean_code_value(raw_val, parse_cfg)
            if not cleaned_code:
                audit_warnings.append({"attr": code, "reason": "invalid_code_shape", "value": raw_val})
                audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_code"}
                continue
            audited[code] = {
                "status": "ok",
                "value": cleaned_code,
                "values": [cleaned_code],
                "span": span,
                "dropped": dropped,
                "components": [],
                "source": "text",
            }
            continue

        # Taxonomic / Composite / Entity leakage guard: rejectDigits blocks identifier/code leaks
        if bool(parse_cfg.get("rejectDigits")) and _DIGIT_RE.search(raw_val):
            audit_warnings.append({"attr": code, "reason": "rejected_digits_leakage", "value": raw_val})
            audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_digits"}
            continue

        # Block bare pure-numeric truncation on taxonomic/composite slots (e.g. "925" truncated from "925纯银")
        if arch in ("taxonomic", "composite") and re.fullmatch(r"[\d.\s/+-]+", raw_val):
            if span and not re.fullmatch(r"[\d.\s/+-]+", span) and _verify_span_in_source(span, product_text, raw_item):
                raw_val = span
            else:
                audit_warnings.append({"attr": code, "reason": "rejected_pure_numeric_concept", "value": raw_val, "span": span})
                audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "rejected_pure_numeric"}
                continue

        # Apply ALL declarative parseConfig & groupingConfig cleaners (stripQuotes, stripSuffixes, etc.)
        final_val = _apply_declarative_parse_cleaners(raw_val, parse_cfg, gcfg)
        if not final_val or _is_unknown_sentinel(final_val):
            audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "none"}
            continue

        audited[code] = {
            "status": "ok",
            "value": final_val,
            "values": [final_val],
            "span": span,
            "dropped": dropped,
            "components": raw_comps,
            "source": "text",
        }

    # Second CPU pass: honor `parseConfig.stripParentAttrPrefix` using sibling parent values in the same node
    for attr in attrs:
        code = attr["code"]
        parse_cfg = attr.get("parseConfig") or {}
        if not parse_cfg.get("stripParentAttrPrefix"):
            continue
        scope_codes = [str(s) for s in (attr.get("scopeAttrCodes") or []) if str(s)]
        slot = audited.get(code)
        if not slot or slot.get("status") != "ok" or not isinstance(slot.get("value"), str):
            continue
        parent_vals: list[str] = []
        for sc in scope_codes:
            ps = audited.get(sc)
            if ps and ps.get("status") == "ok" and isinstance(ps.get("value"), str):
                parent_vals.append(ps["value"])
                if ps.get("span"):
                    parent_vals.append(ps["span"])
        cleaned = _apply_declarative_parse_cleaners(
            slot["value"],
            parse_cfg,
            attr.get("groupingConfig") or {},
            parent_prefixes=parent_vals,
        )
        if cleaned and cleaned != slot["value"]:
            slot["value"] = cleaned
            slot["values"] = [cleaned]

    return audited, audit_warnings


async def _extract_node_attributes_v3(
    *,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore,
    sem_secondary: asyncio.Semaphore,
    attrs: list[dict[str, Any]],
    product_text: str,
    raw_item: dict[str, Any] | None,
    use_secondary_shadow: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], int]:
    """Single-pass joint extraction on Primary + selective concurrent Secondary shadow recall check."""
    if not attrs:
        return {}, {}, 0
    sys_prompt = _build_joint_extract_system_prompt(attrs)
    schema = _build_joint_extract_json_schema(attrs)
    user_msg = f"Product listing:\n{product_text}"
    llm_calls = 0

    # Skip redundant secondary shadow extraction on rich structured KV records (>= 10 non-empty spec fields)
    structured_field_count = 0
    if isinstance(raw_item, dict):
        for k, v in raw_item.items():
            if v is not None and str(v).strip() and not str(v).strip().startswith(("http://", "https://")):
                structured_field_count += 1
    run_shadow = bool(use_secondary_shadow and model_client.has_secondary_model() and structured_field_count < 14)

    async def _call(tier: str) -> Any:
        nonlocal llm_calls
        target_sem = sem_secondary if tier == "secondary" else sem_primary
        async with target_sem:
            llm_calls += 1
            res = await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=user_msg,
                tier="advanced" if tier == "secondary" else "default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=1200,
                response_format=schema,
                temperature_override=0.0,
            )
            return res.parsedJson

    if run_shadow:
        r1, r2 = await asyncio.gather(_call("primary"), _call("secondary"), return_exceptions=True)
        for r_res in (r1, r2):
            if isinstance(r_res, ModelReplayMissError):
                raise r_res
        primary_raw = r1 if isinstance(r1, dict) else {}
        secondary_raw = r2 if isinstance(r2, dict) else None
        primary_err = str(r1) if isinstance(r1, Exception) else None
    else:
        primary_raw = await _call("primary")
        secondary_raw = None
        primary_err = None

    audited_p1, warn_p1 = _audit_extracted_slots(primary_raw, attrs, product_text, raw_item)
    shadow_recovered: list[str] = []
    shadow_disagreements: list[dict[str, Any]] = []

    if secondary_raw is not None:
        audited_p2, _ = _audit_extracted_slots(secondary_raw, attrs, product_text, raw_item)
        # Identify slots missed by primary where secondary found a span-grounded valid value
        missed_attrs = [
            a for a in attrs
            if audited_p1[a["code"]]["status"] == "missing" and audited_p2[a["code"]]["status"] == "ok"
        ]
        # Track disagreements on non-missing slots for audit transparency
        for a in attrs:
            c = a["code"]
            if audited_p1[c]["status"] == "ok" and audited_p2[c]["status"] == "ok":
                v1 = audited_p1[c]["value"]
                v2 = audited_p2[c]["value"]
                if isinstance(v1, str) and isinstance(v2, str):
                    if normalize_alias_key(v1, strip_punctuation=True) != normalize_alias_key(v2, strip_punctuation=True):
                        shadow_disagreements.append({"attr": c, "primary": v1, "secondary": v2})

        # Focused single-pass verification on missed slots ONLY (high recall without latency penalty)
        if missed_attrs:
            focus_prompt = _build_joint_extract_system_prompt(missed_attrs)
            focus_schema = _build_joint_extract_json_schema(missed_attrs)
            try:
                async with sem_primary:
                    llm_calls += 1
                    fres = await model_client.chat_completion(
                        static_system_prompt=focus_prompt,
                        user_content=user_msg,
                        tier="default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=400,
                        response_format=focus_schema,
                        temperature_override=0.0,
                    )
                audited_focus, _ = _audit_extracted_slots(fres.parsedJson, missed_attrs, product_text, raw_item)
                for a in missed_attrs:
                    c = a["code"]
                    if audited_focus[c]["status"] == "ok":
                        audited_focus[c]["source"] = "text_shadow_recovered"
                        audited_p1[c] = audited_focus[c]
                        shadow_recovered.append(c)
            except ModelReplayMissError:
                raise
            except Exception as exc:
                logger.debug("Shadow recall verification skipped due to error: %s", exc)

    # Deterministic Structured-Spec Recall Audit Gate (ZERO silent drops on populated sourceFieldHints!)
    structured_recovered: list[str] = []
    structured_explicit_other: list[str] = []
    if isinstance(raw_item, dict):
        dropped_struct_attrs: list[tuple[dict[str, Any], str, str]] = []
        for attr in attrs:
            code = attr["code"]
            if audited_p1.get(code, {}).get("status") != "missing":
                continue
            if str(audited_p1.get(code, {}).get("source") or "").startswith("rejected_"):
                continue
            hints = [str(h).strip() for h in (attr.get("sourceFieldHints") or []) if str(h).strip()]
            raw_struct_val = ""
            raw_struct_key = ""
            for h in hints:
                v = _nfkc_clean(raw_item.get(h))
                if v:
                    raw_struct_key = h
                    raw_struct_val = v
                    break
            if not raw_struct_val or _is_unknown_sentinel(raw_struct_val):
                continue
            if _is_explicit_other_token(raw_struct_val):
                audited_p1[code] = {
                    "status": "explicit_other",
                    "value": None,
                    "values": [],
                    "span": raw_struct_val,
                    "dropped": "",
                    "components": [],
                    "source": "explicit_other",
                }
                structured_explicit_other.append(code)
                continue
            dropped_struct_attrs.append((attr, raw_struct_key, raw_struct_val))

        if dropped_struct_attrs:
            rec_attrs = [t[0] for t in dropped_struct_attrs]
            kv_lines = "\n".join(
                f"- [{t[1]}] ({t[0]['code']} / {t[0].get('label', t[0]['code'])}): {t[2]}"
                for t in dropped_struct_attrs
            )
            rec_prompt = (
                _build_joint_extract_system_prompt(rec_attrs)
                + "\n\nSTRUCTURED RECOVERY MODE: Each field below is populated in the structured catalog.\n"
                "Decompose each field into its core target `value` (keeping intrinsic subtype/color qualifiers) and move orthogonal decorations/excluded modifiers into `dropped`.\n"
                "Set `value`=null ONLY if zero target substance remains after stripping excluded modifiers."
            )
            rec_schema = _build_joint_extract_json_schema(rec_attrs)
            try:
                async with sem_primary:
                    llm_calls += 1
                    rres = await model_client.chat_completion(
                        static_system_prompt=rec_prompt,
                        user_content=f"Populated structured fields to decompose:\n{kv_lines}",
                        tier="default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=420,
                        response_format=rec_schema,
                        temperature_override=0.0,
                    )
                audited_rec, _ = _audit_extracted_slots(rres.parsedJson, rec_attrs, product_text, raw_item)
                for a, _fk, _fv in dropped_struct_attrs:
                    c = a["code"]
                    if audited_rec.get(c, {}).get("status") == "ok":
                        audited_rec[c]["source"] = "text_structured_recovered"
                        audited_p1[c] = audited_rec[c]
                        structured_recovered.append(c)
            except ModelReplayMissError:
                raise
            except Exception as exc:
                warn_p1.append({"attr": ",".join(a["code"] for a in rec_attrs), "reason": f"structured_recovery_error:{exc}"})

    # Mine intra-item bilingual hints directly from structured sourceFieldHints (zero LLM cost!)
    bilingual_witnesses: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for attr in attrs:
        code = attr["code"]
        if resolve_archetype(attr) != "entity":
            continue
        strip_sfx = (attr.get("groupingConfig") or {}).get("stripSuffixes") or []
        # Check intra-field bilingual apposition in extracted span
        span_text = audited_p1.get(code, {}).get("span") or ""
        bp = _extract_bilingual_pair_from_text(span_text)
        if bp:
            bilingual_witnesses[code].append((_strip_entity_suffixes(bp[0], strip_sfx), _strip_entity_suffixes(bp[1], strip_sfx)))
        # Check paired sourceFieldHints in raw_item (e.g. latin field + localized field)
        hints = attr.get("sourceFieldHints") or []
        if isinstance(raw_item, dict) and len(hints) >= 2:
            lat_vals: list[str] = []
            cjk_vals: list[str] = []
            for h in hints:
                hv = _strip_entity_suffixes(_nfkc_clean(raw_item.get(h)), strip_sfx)
                if not hv or _is_unknown_sentinel(hv):
                    continue
                bp2 = _extract_bilingual_pair_from_text(hv)
                if bp2:
                    bilingual_witnesses[code].append((_strip_entity_suffixes(bp2[0], strip_sfx), _strip_entity_suffixes(bp2[1], strip_sfx)))
                elif _script_kind(hv) == "latin":
                    lat_vals.append(hv)
                elif _script_kind(hv) == "cjk":
                    cjk_vals.append(hv)
            if len(lat_vals) == 1 and len(cjk_vals) == 1:
                bilingual_witnesses[code].append((lat_vals[0], cjk_vals[0]))

    trace = {
        "primaryError": primary_err,
        "auditWarnings": warn_p1,
        "shadowRecovered": shadow_recovered,
        "shadowDisagreements": shadow_disagreements,
        "structuredRecovered": structured_recovered,
        "structuredExplicitOther": structured_explicit_other,
        "bilingualWitnesses": {k: [list(p) for p in v] for k, v in bilingual_witnesses.items()},
    }
    return audited_p1, trace, llm_calls


# ==============================================================================
# Stage 2: ROI-Grounded 3-Way Visual Supplementation
# ==============================================================================


def _build_grounding_prompt(regions: list[dict[str, Any]]) -> str:
    reg_lines = [f'- "{r["key"]}": {r["desc"]}' for r in regions]
    return (
        "You are a precise product visual localizer.\n"
        "Locate bounding box integers x1, y1, x2, y2 in [0, 1000] normalized coordinates for each requested region on the PRIMARY product.\n"
        "Requested regions:\n"
        + "\n".join(reg_lines)
        + "\n\nRules:\n"
        "1. Set `multiProductCollage=true` if the image shows multiple distinct products side-by-side without one dominant primary product.\n"
        "2. For each region, set `visible=false` or `occluded=true` if the part is cut off, hidden behind an obstacle, too blurry, or absent.\n"
        "3. Coordinates must be integers between 0 and 1000 with x2 > x1 and y2 > y1 (use 0,0,0,0 when not visible).\n"
        "Return strict JSON only."
    )


def _build_grounding_schema(region_keys: list[str]) -> dict[str, Any]:
    reg_props: dict[str, Any] = {}
    for rk in region_keys:
        reg_props[rk] = {
            "type": "object",
            "properties": {
                "x1": {"type": "integer", "minimum": 0, "maximum": 1000},
                "y1": {"type": "integer", "minimum": 0, "maximum": 1000},
                "x2": {"type": "integer", "minimum": 0, "maximum": 1000},
                "y2": {"type": "integer", "minimum": 0, "maximum": 1000},
                "visible": {"type": "boolean"},
                "occluded": {"type": "boolean"},
            },
            "required": ["x1", "y1", "x2", "y2", "visible", "occluded"],
            "additionalProperties": False,
        }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "roi_grounding",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "multiProductCollage": {"type": "boolean"},
                    "regions": {
                        "type": "object",
                        "properties": reg_props,
                        "required": region_keys,
                        "additionalProperties": False,
                    },
                },
                "required": ["multiProductCollage", "regions"],
                "additionalProperties": False,
            },
        },
    }


def _build_visual_attr_prompt_and_schema(attr: dict[str, Any]) -> tuple[str, dict[str, Any], bool]:
    """Compile declarative ROI visual prompt & strict JSON schema (zero free-text rationale contradiction)."""
    code = attr["code"]
    label = attr.get("label") or code
    icfg = attr.get("imageConfig") or {}
    vmode = str(icfg.get("visualMode") or "appearance").strip().lower()
    hint = _nfkc_clean(icfg.get("visualPrompt") or attr.get("extractionHint") or attr.get("description") or "")
    contrast_boundary = _nfkc_clean(icfg.get("contrastBoundary") or "")
    visual_schema = icfg.get("visualSchema") if isinstance(icfg.get("visualSchema"), dict) else {}

    if vmode == "ocr":
        sys_prompt = (
            f"You are a strict product OCR reader for attribute `{code}` ({label}).\n"
            "Read ONLY clearly legible printed text or mark directly on the primary product itself.\n"
            "Ignore packaging boxes, price tags, watermarks, and background text. NEVER guess if the text is unreadable.\n"
            + (f"Additional guidance: {hint}\n" if hint else "")
            + 'Return strict JSON: {"status": "ok|uncertain|occluded", "printedText": "<exact legible text or null>", "value": "<clean standard name or null>"}'
        )
        schema = {
            "type": "json_schema",
            "json_schema": {
                "name": f"vis_ocr_{code}",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "status": {"type": "string", "enum": ["ok", "uncertain", "occluded"]},
                        "printedText": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                        "value": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    },
                    "required": ["status", "printedText", "value"],
                    "additionalProperties": False,
                },
            },
        }
        return sys_prompt, schema, True

    obs_props: dict[str, Any] = {}
    obs_req: list[str] = []
    if contrast_boundary:
        obs_props["confoundingBoundary"] = {"type": "string"}
        obs_req.append("confoundingBoundary")
    for k, opts in visual_schema.items():
        if isinstance(opts, list) and opts:
            obs_props[str(k)] = {"type": "string", "enum": [str(o) for o in opts]}
            obs_req.append(str(k))
    if not obs_props:
        obs_props["primaryCue"] = {"type": "string"}
        obs_req.append("primaryCue")

    value_field = str(icfg.get("valueField") or "").strip()
    derived_from_obs = bool(value_field and value_field in obs_props)

    extra_rules: list[str] = [
        f"你是商品实拍图视觉属性标注员，负责根据裁剪后的目标区域局部图判断属性「{label}」（{code}）。",
        "核心原则：只要局部图中目标特征清晰可见，请直接选择最符合视觉事实的枚举项，并将 `status` 设为 `ok`；仅当目标被明显遮挡、裁切缺失、严重模糊或完全无法辨认时，才选「不确定」并将 `status` 设为 `uncertain` 或 `occluded`。",
        "严禁编造像素里看不见的内部规格参数。",
        "务必保持 `observations` 各字段之间高度一致。",
    ]
    if contrast_boundary:
        extra_rules.append(
            f"内外轮廓分离要求：先在 `observations.confoundingBoundary` 简要描述「{contrast_boundary}」，"
            "再严格只按内部目标区域本身做出最终判断，绝不被外圈/周边装饰轮廓干扰。"
        )
    if hint:
        extra_rules.append(f"属性判别标准：{hint}")

    top_props: dict[str, Any] = {
        "observations": {
            "type": "object",
            "properties": obs_props,
            "required": obs_req,
            "additionalProperties": False,
        },
        "status": {"type": "string", "enum": ["ok", "uncertain", "occluded"]},
    }
    top_req = ["observations", "status"]
    if not derived_from_obs:
        top_props["value"] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
        top_req.append("value")

    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": f"vis_attr_{code}",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": top_props,
                "required": top_req,
                "additionalProperties": False,
            },
        },
    }
    return "\n".join(extra_rules), schema, False


def _enforce_visual_observation_consistency(
    parsed: Any,
    attr: dict[str, Any],
) -> tuple[bool, str | None, dict[str, Any], str]:
    """Validate structured observation-to-value rules declared in `imageConfig` (code-derived when valueField set)."""
    if not isinstance(parsed, dict):
        return False, None, {}, "invalid_json"
    status = str(parsed.get("status") or "uncertain").strip().lower()
    obs = parsed.get("observations") if isinstance(parsed.get("observations"), dict) else {}
    icfg = attr.get("imageConfig") or {}
    value_field = str(icfg.get("valueField") or "").strip()

    if value_field and value_field in obs:
        raw_val = _nfkc_clean(obs.get(value_field))
    else:
        raw_val = _nfkc_clean(parsed.get("value"))

    if status != "ok" or not raw_val or _is_unknown_sentinel(raw_val) or _is_explicit_other_token(raw_val):
        return False, None, obs, f"open_exit_{status}"

    # Deterministic observationValueRules consistency check if declared in imageConfig
    obs_map = icfg.get("observationValueRules")
    if isinstance(obs_map, list):
        for rule in obs_map:
            if not isinstance(rule, dict):
                continue
            when = rule.get("when") or {}
            if not isinstance(when, dict) or not when:
                continue
            if all(_nfkc_clean(obs.get(k)) == _nfkc_clean(v) for k, v in when.items()):
                if rule.get("abstain"):
                    return False, None, obs, f"obs_rule_abstain:{when}"
                forced = _nfkc_clean(rule.get("forceValue"))
                allowed = [normalize_alias_key(x, strip_punctuation=True) for x in (rule.get("allowedValues") or [])]
                if forced:
                    raw_val = forced
                elif allowed and normalize_alias_key(raw_val, strip_punctuation=True) not in allowed:
                    return False, None, obs, f"obs_value_mismatch:{when}!={raw_val}"
                break

    return True, raw_val, obs, "ok"


async def _supplement_visual_v3(
    *,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore,
    sem_secondary: asyncio.Semaphore,
    http_client: httpx.AsyncClient,
    attrs: list[dict[str, Any]],
    extracted: dict[str, dict[str, Any]],
    images: list[str],
    image_budget: dict[str, Any],
    product_text: str = "",
    use_secondary: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], int]:
    """ROI-grounded 3-way visual supplementation with white-balance flip abstention."""
    missing_vis_attrs = [
        a for a in attrs
        if str(a.get("imagePolicy") or "never") in ("on_missing", "on_ambiguous", "always")
        and (
            str(a.get("imagePolicy")) == "always"
            or (
                str(a.get("imagePolicy")) == "on_ambiguous"
                and extracted.get(a["code"], {}).get("status") in ("missing", "ambiguous")
            )
            or extracted.get(a["code"], {}).get("status") == "missing"
        )
    ]
    if not missing_vis_attrs or not images:
        return extracted, {"triggered": False, "reason": "no_missing_visual_attrs_or_images", "perAttr": {}}, 0

    llm_calls = 0
    per_attr_trace: dict[str, Any] = {}

    # Gate V0: Download & quality pre-gate (CPU Pillow)
    try:
        raw_bytes = await load_image_bytes(images[0], http_client=http_client, timeout=15.0)
        full_rgb = decode_rgb_image(raw_bytes)
    except (ReplayError, ModelReplayMissError):
        raise
    except Exception as exc:
        return extracted, {"triggered": True, "abstainedAll": True, "reason": f"image_load_failed: {exc}", "perAttr": {}}, 0

    w, h = full_rgb.size
    sharpness = compute_sharpness_score(full_rgb)
    if min(w, h) < 100 or sharpness < 10.0:
        return extracted, {
            "triggered": True,
            "abstainedAll": True,
            "reason": f"quality_gate_failed(size={w}x{h}, sharpness={sharpness})",
            "perAttr": {},
        }, 0

    # Gate V1: Native 8B ROI Grounding (1 call for all distinct target regions)
    region_specs: dict[str, dict[str, Any]] = {}
    for a in missing_vis_attrs:
        icfg = a.get("imageConfig") or {}
        rkey = str(icfg.get("targetRegion") or "primary_object").strip()
        rdesc = _nfkc_clean(icfg.get("regionDescription") or rkey)
        min_px = int(icfg.get("minCropPx") or 40)
        if rkey not in region_specs:
            region_specs[rkey] = {"key": rkey, "desc": rdesc, "minPx": min_px}
        else:
            region_specs[rkey]["minPx"] = min(region_specs[rkey]["minPx"], min_px)

    full_prep = encode_pil_image(
        full_rgb,
        max_pixels=int(image_budget.get("standardMaxPixels", 256 * 28 * 28)),
        output_format="JPEG",
        jpeg_quality=90,
    )
    region_keys = sorted(region_specs.keys())
    grounding_data: dict[str, Any] = {}
    try:
        async with sem_primary:
            llm_calls += 1
            gres = await model_client.chat_completion(
                static_system_prompt=_build_grounding_prompt([region_specs[k] for k in region_keys]),
                user_content=[
                    {"type": "image_url", "image_url": {"url": full_prep.dataUrl}},
                    {"type": "text", "text": "Locate the requested regions on the primary product."},
                ],
                tier="default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=180,
                retry_on_truncation=False,
                response_format=_build_grounding_schema(region_keys),
                temperature_override=0.0,
            )
        grounding_data = gres.parsedJson if isinstance(gres.parsedJson, dict) else {}
    except (ReplayError, ModelReplayMissError):
        raise
    except Exception as exc:
        grounding_data = {"error": str(exc)}

    if grounding_data.get("multiProductCollage") is True:
        return extracted, {
            "triggered": True,
            "abstainedAll": True,
            "reason": "multi_product_collage_abstain",
            "grounding": grounding_data,
            "perAttr": {},
        }, llm_calls

    # Gate V2: Native-res Pillow ROI cropping + Gray-World white balance (NEVER silently fall back to uncropped full image!)
    region_crops: dict[str, dict[str, Any]] = {}
    raw_regions = grounding_data.get("regions") if isinstance(grounding_data.get("regions"), dict) else {}
    for rk in region_keys:
        rinfo = raw_regions.get(rk) if isinstance(raw_regions.get(rk), dict) else None
        if rinfo is not None:
            if not rinfo.get("visible", True) or rinfo.get("occluded", False):
                region_crops[rk] = {"valid": False, "reason": "region_occluded_or_invisible", "grounding": rinfo}
                continue
            # Support both explicit bounded {x1,y1,x2,y2} and legacy [x1,y1,x2,y2] bbox
            if all(k in rinfo for k in ("x1", "y1", "x2", "y2")):
                bbox_coords = [rinfo["x1"], rinfo["y1"], rinfo["x2"], rinfo["y2"]]
            else:
                bbox_coords = rinfo.get("bbox")
            cropped, cmeta = crop_normalized_bbox(
                full_rgb,
                bbox_coords,
                pad_ratio=0.08,
                min_px=region_specs[rk]["minPx"],
            )
            if cropped is not None:
                wb_img, wb_meta = apply_gray_world_white_balance(cropped)
                region_crops[rk] = {
                    "valid": True,
                    "rawImg": cropped,
                    "wbImg": wb_img,
                    "cropMeta": cmeta,
                    "wbMeta": wb_meta,
                    "fallbackFull": False,
                }
            else:
                region_crops[rk] = {"valid": False, "reason": cmeta.get("reason", "bad_bbox"), "cropMeta": cmeta}
        else:
            region_crops[rk] = {
                "valid": False,
                "reason": "grounding_failed",
                "groundingError": grounding_data.get("error"),
            }

    # Gate V3: Concurrent 3-Way Visual Voting per missing visual attribute
    async def _eval_one_attr(attr: dict[str, Any]) -> tuple[str, dict[str, Any] | None, dict[str, Any], int]:
        code = attr["code"]
        icfg = attr.get("imageConfig") or {}
        rkey = str(icfg.get("targetRegion") or "primary_object").strip()
        lighting_sensitive = bool(icfg.get("lightingSensitive", False))
        crop_entry = region_crops.get(rkey) or {"valid": False, "reason": "missing_region"}
        local_calls = 0

        if not crop_entry.get("valid"):
            return code, None, {
                "region": rkey,
                "decision": "abstain",
                "reason": crop_entry.get("reason", "invalid_roi"),
                "cropMeta": crop_entry.get("cropMeta"),
            }, 0

        sys_prompt, schema, is_ocr = _build_visual_attr_prompt_and_schema(attr)
        max_px = int(
            image_budget.get("ocrMaxPixels", 1280 * 28 * 28)
            if is_ocr
            else image_budget.get("standardMaxPixels", 256 * 28 * 28)
        )
        raw_prep = encode_pil_image(crop_entry["rawImg"], max_pixels=max_px, output_format="JPEG", jpeg_quality=92)
        wb_prep = (
            encode_pil_image(crop_entry["wbImg"], max_pixels=max_px, output_format="JPEG", jpeg_quality=92)
            if lighting_sensitive
            else None
        )

        async def _call_vis(img_url: str, tier: str, note: str) -> Any:
            nonlocal local_calls
            target_sem = sem_secondary if tier == "secondary" else sem_primary
            async with target_sem:
                local_calls += 1
                res = await model_client.chat_completion(
                    static_system_prompt=sys_prompt,
                    user_content=[
                        {"type": "image_url", "image_url": {"url": img_url}},
                        {"type": "text", "text": note},
                    ],
                    tier="advanced" if tier == "secondary" else "default",
                    thinking=False,
                    expect_json=True,
                    max_completion_tokens_override=180,
                    response_format=schema,
                    temperature_override=0.0,
                )
                return res.parsedJson

        tasks: list[Any] = [
            _call_vis(raw_prep.dataUrl, "primary", f"Classify `{code}` from this cropped product image."),
        ]
        has_wb = wb_prep is not None
        if has_wb:
            tasks.append(_call_vis(wb_prep.dataUrl, "primary", f"Classify `{code}` from this white-balanced cropped product image."))
        has_sec = bool(use_secondary and model_client.has_secondary_model())
        if has_sec:
            tasks.append(_call_vis(raw_prep.dataUrl, "secondary", f"Classify `{code}` from this cropped product image."))

        outs = await asyncio.gather(*tasks, return_exceptions=True)
        for out in outs:
            if isinstance(out, ModelReplayMissError):
                raise out
        idx = 0
        v1_raw = outs[idx] if not isinstance(outs[idx], Exception) else {"error": str(outs[idx])}
        idx += 1
        v2_raw = None
        if has_wb:
            v2_raw = outs[idx] if not isinstance(outs[idx], Exception) else {"error": str(outs[idx])}
            idx += 1
        v3_raw = None
        if has_sec:
            v3_raw = outs[idx] if not isinstance(outs[idx], Exception) else {"error": str(outs[idx])}

        ok1, val1, obs1, reason1 = _enforce_visual_observation_consistency(v1_raw, attr)
        if not ok1 or not val1:
            return code, None, {
                "region": rkey,
                "cropMeta": crop_entry.get("cropMeta"),
                "wbMeta": crop_entry.get("wbMeta") if has_wb else None,
                "view1": v1_raw,
                "view2": v2_raw,
                "view3": v3_raw,
                "observations": obs1,
                "decision": "abstain",
                "reason": reason1,
            }, local_calls

        k1 = normalize_alias_key(val1, strip_punctuation=True)

        # Lighting-flip abstention check (View 1 Raw vs View 2 White-Balanced)
        if has_wb and isinstance(v2_raw, dict) and "error" not in v2_raw:
            ok2, val2, obs2, reason2 = _enforce_visual_observation_consistency(v2_raw, attr)
            k2 = normalize_alias_key(val2 or "", strip_punctuation=True)
            if not ok2 or not k2:
                return code, None, {
                    "region": rkey,
                    "cropMeta": crop_entry.get("cropMeta"),
                    "wbMeta": crop_entry.get("wbMeta"),
                    "view1": v1_raw,
                    "view2": v2_raw,
                    "view3": v3_raw,
                    "observations": obs1,
                    "decision": "abstain",
                    "reason": f"wb_view_abstained:{reason2}",
                }, local_calls
            if k1 != k2:
                return code, None, {
                    "region": rkey,
                    "cropMeta": crop_entry.get("cropMeta"),
                    "wbMeta": crop_entry.get("wbMeta"),
                    "view1": v1_raw,
                    "view2": v2_raw,
                    "view3": v3_raw,
                    "observations": obs1,
                    "decision": "abstain",
                    "reason": f"lighting_flip_disagreement:{val1}_vs_{val2}",
                }, local_calls

        # Heterogeneous secondary VLM consensus check:
        # 1. If secondary returned status=ok with a contradicting class -> ABSTAIN.
        # 2. If secondary explicitly returned status=uncertain/occluded or failed observation rules -> ABSTAIN
        #    (only transport/generation errors degrade gracefully to primary).
        if has_sec and isinstance(v3_raw, dict) and "error" not in v3_raw:
            ok3, val3, obs3, reason3 = _enforce_visual_observation_consistency(v3_raw, attr)
            if ok3 and val3:
                k3 = normalize_alias_key(val3, strip_punctuation=True)
                if k3 != k1 and not (k3 in k1 or k1 in k3):
                    return code, None, {
                        "region": rkey,
                        "cropMeta": crop_entry.get("cropMeta"),
                        "wbMeta": crop_entry.get("wbMeta") if has_wb else None,
                        "view1": v1_raw,
                        "view2": v2_raw,
                        "view3": v3_raw,
                        "observations": obs1,
                        "decision": "abstain",
                        "reason": f"heterogeneous_vlm_conflict:{val1}_vs_{val3}",
                    }, local_calls
            else:
                obs_conflict: str | None = None
                for ok_key, ov1 in obs1.items():
                    if ok_key == "confoundingBoundary":
                        continue
                    ov3 = obs3.get(ok_key)
                    s1, s3 = _nfkc_clean(ov1), _nfkc_clean(ov3)
                    if s1 and s3 and not _is_unknown_sentinel(s1) and not _is_unknown_sentinel(s3):
                        if normalize_alias_key(s1, strip_punctuation=True) != normalize_alias_key(s3, strip_punctuation=True):
                            obs_conflict = f"{ok_key}:{s1}_vs_{s3}"
                            break
                return code, None, {
                    "region": rkey,
                    "cropMeta": crop_entry.get("cropMeta"),
                    "wbMeta": crop_entry.get("wbMeta") if has_wb else None,
                    "view1": v1_raw,
                    "view2": v2_raw,
                    "view3": v3_raw,
                    "observations": obs1,
                    "decision": "abstain",
                    "reason": (
                        f"heterogeneous_uncertain_obs_conflict:{obs_conflict}"
                        if obs_conflict
                        else f"heterogeneous_secondary_abstain:{reason3 or 'uncertain'}"
                    ),
                }, local_calls

        # Declarative cross-modal / cross-attribute conflict guard (zero pixel-threshold heuristics!):
        # Supports general `valueConflictRules` (`textTokens` and/or `attrTokens`) plus legacy `bimodalRequiredValues`.
        conflict_rules: list[dict[str, Any]] = []
        for raw_rule in (icfg.get("valueConflictRules") or []):
            if isinstance(raw_rule, dict):
                conflict_rules.append(raw_rule)
        bimodal_req = [str(v).strip() for v in (icfg.get("bimodalRequiredValues") or []) if str(v).strip()]
        bimodal_toks = [str(t).strip() for t in (icfg.get("bimodalConflictTextTokens") or []) if str(t).strip()]
        if bimodal_req and bimodal_toks:
            conflict_rules.append({"values": bimodal_req, "textTokens": bimodal_toks})
        if conflict_rules:
            all_text_vals = (
                product_text
                + " "
                + " ".join(
                    str(s.get("span") or "") + " " + str(s.get("value") or "")
                    for s in extracted.values()
                    if isinstance(s, dict) and s.get("status") == "ok"
                )
            ).casefold()
            for crule in conflict_rules:
                target_vals = [
                    normalize_alias_key(str(v), strip_punctuation=True)
                    for v in (crule.get("values") or [])
                    if str(v).strip()
                ]
                if target_vals and k1 not in target_vals:
                    continue
                t_toks = [str(t).strip().casefold() for t in (crule.get("textTokens") or []) if str(t).strip()]
                hit_tok = next((t for t in t_toks if t in all_text_vals), None)
                if hit_tok:
                    return code, None, {
                        "region": rkey,
                        "cropMeta": crop_entry.get("cropMeta"),
                        "view1": v1_raw,
                        "view2": v2_raw,
                        "view3": v3_raw,
                        "decision": "abstain",
                        "reason": f"visual_text_conflict:{hit_tok}",
                    }, local_calls
                attr_tok_map = crule.get("attrTokens") or {}
                if isinstance(attr_tok_map, dict):
                    for ref_ac, ref_toks in attr_tok_map.items():
                        ref_slot = extracted.get(str(ref_ac))
                        if not isinstance(ref_slot, dict) or ref_slot.get("status") != "ok":
                            continue
                        ref_blob = " ".join(
                            str(ref_slot.get(fld) or "") for fld in ("value", "rawValue", "span")
                        ).casefold()
                        hit_at = next(
                            (str(t).strip().casefold() for t in (ref_toks or []) if str(t).strip() and str(t).strip().casefold() in ref_blob),
                            None,
                        )
                        if hit_at:
                            return code, None, {
                                "region": rkey,
                                "cropMeta": crop_entry.get("cropMeta"),
                                "view1": v1_raw,
                                "view2": v2_raw,
                                "view3": v3_raw,
                                "decision": "abstain",
                                "reason": f"visual_attr_conflict:{ref_ac}:{hit_at}",
                            }, local_calls

        slot_val = {
            "status": "ok",
            "value": val1,
            "values": [val1],
            "span": "",
            "dropped": "",
            "components": [],
            "source": "image",
            "visualObservations": obs1,
        }
        return code, slot_val, {
            "region": rkey,
            "cropMeta": crop_entry.get("cropMeta"),
            "wbMeta": crop_entry.get("wbMeta") if has_wb else None,
            "view1": v1_raw,
            "view2": v2_raw,
            "view3": v3_raw,
            "observations": obs1,
            "mappedValue": val1,
            "decision": "accepted",
            "reason": "consensus_ok",
        }, local_calls

    vis_results = await asyncio.gather(*[_eval_one_attr(a) for a in missing_vis_attrs])
    updated = dict(extracted)
    accepted_codes: list[str] = []
    for code, slot_val, attr_trace, calls in vis_results:
        llm_calls += calls
        per_attr_trace[code] = attr_trace
        if slot_val is not None:
            updated[code] = slot_val
            accepted_codes.append(code)

    vis_trace = {
        "triggered": True,
        "imageSize": [w, h],
        "sharpness": sharpness,
        "grounding": grounding_data,
        "acceptedAttrs": accepted_codes,
        "perAttr": per_attr_trace,
    }
    return updated, vis_trace, llm_calls


# ==============================================================================
# Stage 3: Order-Invariant Corpus-Level Canonicalization
# ==============================================================================


class _ConstrainedUnionFind:
    """Deterministic constrained clustering enforcing cluster-level CANNOT_LINK barriers."""

    def __init__(self, items: list[str]) -> None:
        self.parent: dict[str, str] = {x: x for x in items}
        self.members: dict[str, set[str]] = {x: {x} for x in items}
        self.cannot_link: dict[str, set[str]] = {x: set() for x in items}

    def add_cannot_link(self, a: str, b: str) -> None:
        if a == b or a not in self.parent or b not in self.parent:
            return
        self.cannot_link[a].add(b)
        self.cannot_link[b].add(a)

    def find(self, x: str) -> str:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def can_merge(self, a: str, b: str) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        for ma in self.members[ra]:
            if self.cannot_link[ma] & self.members[rb]:
                return False
        return True

    def try_merge(self, a: str, b: str) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        if not self.can_merge(ra, rb):
            return False
        # Deterministic root selection by UTF-8 order
        keep, drop = (ra, rb) if ra < rb else (rb, ra)
        self.parent[drop] = keep
        self.members[keep] |= self.members[drop]
        del self.members[drop]
        return True

    def clusters(self) -> list[list[str]]:
        out = [sorted(ms) for ms in self.members.values()]
        out.sort(key=lambda c: c[0])
        return out


def _elect_canonical_name(
    cluster: list[str],
    freqs: Counter[str],
    frames: dict[str, dict[str, Any]] | None = None,
    *,
    prefer_cjk: bool = True,
    narrower_keys: set[str] | None = None,
) -> str:
    """100% deterministic canonical display-name election (order-invariant, attested-only!)."""
    n_keys = narrower_keys or set()
    scored: list[tuple[tuple[Any, ...], str]] = []
    for u in cluster:
        fr = (frames or {}).get(u) or {}
        nk = normalize_alias_key(u, strip_punctuation=True)
        dropped_cnt = len(fr.get("droppedModifiers") or [])
        is_clean_core = 1 if (fr.get("isCleanCore", True) and dropped_cnt == 0 and not fr.get("isNicknameOrAlias")) else 0
        # Lexical integrity floor: demote 1-char CJK fragments strictly below >=2-char aliases
        not_single_cjk = 0 if (prefer_cjk and _cjk_char_len(u) == 1 and not _has_latin(u)) else 1
        # Exclude narrower folded degree/grade variants whenever a clean base exists in the cluster
        is_base_form = 0 if (nk and nk in n_keys) else 1
        is_cjk = 1 if (prefer_cjk and _has_cjk(u) and not _has_latin(u)) else (0 if prefer_cjk else 1)
        has_any_cjk = 1 if (prefer_cjk and _has_cjk(u)) else 0
        key = (
            not_single_cjk,
            is_base_form,
            is_clean_core,
            is_cjk,
            has_any_cjk,
            freqs.get(u, 0),
            -len(u),
        )
        scored.append((key, u))
    # Sort descending on numeric tuple, ascending on UTF-8 string for deterministic tie-break
    scored.sort(key=lambda item: (tuple(-x for x in item[0]), item[1]))
    return scored[0][1]


def _char_bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _build_zero_embedding_candidate_pairs(
    reps: list[str],
    frames: dict[str, dict[str, Any]],
    *,
    max_neighbors_per_rep: int = 20,
) -> set[tuple[str, str]]:
    """Pure-CPU, zero-embedding, symmetric, degree-bounded candidate pair blocker (scales smoothly past 5,000+ reps!)."""
    pairs: set[tuple[str, str]] = set()
    n = len(reps)
    if n < 2:
        return pairs

    # Channel 1: Concept-card / facet-pivot inverted index (exact key & synonym bridge intersection)
    key_inv: dict[str, list[str]] = defaultdict(list)
    norm_map: dict[str, str] = {}
    bigrams_map: dict[str, set[str]] = {}
    bigram_inv: dict[str, list[str]] = defaultdict(list)
    rep_keys: dict[str, set[str]] = {}

    for r in reps:
        nk = normalize_alias_key(r, strip_punctuation=True)
        norm_map[r] = nk
        bg = _char_bigrams(nk)
        bigrams_map[r] = bg
        for b in bg:
            bigram_inv[b].append(r)

        fr = frames.get(r) or {}
        keys: set[str] = set()
        if nk:
            keys.add(f"s:{nk}")
        cn = normalize_alias_key(str(fr.get("canonicalCn") or ""), strip_punctuation=True)
        if cn and len(cn) >= 2:
            keys.add(f"cn:{cn}")
            keys.add(f"s:{cn}")
        for syn in (fr.get("synonymsZh") or []):
            sn = normalize_alias_key(str(syn), strip_punctuation=True)
            if sn and len(sn) >= 2:
                keys.add(f"s:{sn}")
        ik = fr.get("identityKey")
        if ik is not None:
            keys.add(f"ik:{ik}")
        for pv in (fr.get("corePivots") or ()):
            pstr = str(pv).strip()
            if pstr and len(pstr) >= 2:
                keys.add(f"pv:{pstr}")
        rep_keys[r] = keys
        for k in keys:
            key_inv[k].append(r)

    # Accumulate scored symmetric neighbor candidates per rep (high-frequency stop buckets capped to prevent quadratic blowup)
    key_bucket_cap = 40
    bigram_bucket_cap = 60
    scored_neighbors: dict[str, dict[str, float]] = defaultdict(dict)

    for k, bucket in key_inv.items():
        if not (2 <= len(bucket) <= key_bucket_cap):
            continue
        weight = 3.0 if k.startswith(("ik:", "cn:", "s:")) else 2.0
        sb = sorted(set(bucket))
        for i, a in enumerate(sb):
            for b in sb[i + 1:]:
                if weight > scored_neighbors[a].get(b, 0.0):
                    scored_neighbors[a][b] = weight
                if weight > scored_neighbors[b].get(a, 0.0):
                    scored_neighbors[b][a] = weight

    # Channel 2 & 3: Substring inclusion + Character bigram Jaccard >= 0.45 via bounded inverted index
    for r in reps:
        nk1 = norm_map[r]
        bg1 = bigrams_map[r]
        neighbor_cands: set[str] = set()
        for b in bg1:
            lst = bigram_inv.get(b) or []
            if len(lst) <= bigram_bucket_cap:
                neighbor_cands.update(lst)
        if _cjk_char_len(nk1) == 1 and len(nk1) == 1 and n <= 400:
            for other in reps:
                nk2 = norm_map[other]
                if other != r and nk1 in nk2 and 2 <= len(nk2) <= 5:
                    neighbor_cands.add(other)
        for other in neighbor_cands:
            if other <= r:
                continue
            nk2 = norm_map[other]
            min_l = min(len(nk1), len(nk2))
            score = 0.0
            if min_l >= 2 and (nk1 in nk2 or nk2 in nk1):
                score = 2.5
            elif min_l == 1 and max(len(nk1), len(nk2)) <= 5 and (nk1 in nk2 or nk2 in nk1):
                score = 1.5
            else:
                bg2 = bigrams_map[other]
                if bg1 and bg2:
                    inter = len(bg1 & bg2)
                    union = len(bg1 | bg2)
                    jacc = (inter / float(union)) if union > 0 else 0.0
                    if jacc >= 0.45:
                        score = 1.0 + jacc
            if score > 0.0:
                if score > scored_neighbors[r].get(other, 0.0):
                    scored_neighbors[r][other] = score
                if score > scored_neighbors[other].get(r, 0.0):
                    scored_neighbors[other][r] = score

    # Symmetric bounded degree selection: each rep keeps at most `max_neighbors_per_rep` strongest neighbors
    cap = max(4, int(max_neighbors_per_rep))
    for r in reps:
        nmap = scored_neighbors.get(r)
        if not nmap:
            continue
        top = sorted(nmap.items(), key=lambda kv: (-kv[1], kv[0]))[:cap]
        for other, _sc in top:
            a, b = (r, other) if r < other else (other, r)
            pairs.add((a, b))

    return pairs


async def _canonicalize_concept_or_composite_attr(
    *,
    store: ProductIntelStore,
    profile_id: str,
    scope_key: str,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore,
    sem_secondary: asyncio.Semaphore,
    attr: dict[str, Any],
    unique_values: list[str],
    freqs: Counter[str],
    extracted_components: dict[str, set[tuple[str, ...]]],
    use_secondary_critic: bool = True,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]], dict[str, Any], int]:
    """Order-invariant, zero-embedding, counterexample-witness canonicalizer for `taxonomic` & `composite`."""
    if not unique_values:
        return [], [], {"uniqueCount": 0, "clusters": []}, 0

    arch = resolve_archetype(attr)
    gcfg = attr.get("groupingConfig") or {}
    label = attr.get("label") or attr["code"]
    domain_key = str(gcfg.get("vocabDomain") or attr["code"]).strip()
    target_facet = _nfkc_clean(gcfg.get("targetFacet") or attr.get("description") or label)
    exclude_facets = [str(x) for x in (gcfg.get("excludeFacets") or []) if str(x)]
    two_tone_composite = bool(gcfg.get("coordinateCompositeConcept", arch == "composite"))
    excl_str = ", ".join(exclude_facets) if exclude_facets else "none"
    llm_calls = 0

    # ALWAYS include explicit `targetFacet`, `excludeFacets`, and `coordinateCompositeConcept` in `policy_hash`
    # even for shared `vocabDomain` so attributes with different folding policies NEVER leak cached verdicts!
    has_shared_domain = bool(str(gcfg.get("vocabDomain") or "").strip())
    explicit_target_facet = _nfkc_clean(gcfg.get("targetFacet") or "")
    policy_payload = json.dumps(
        {
            "v": 4,
            "domain": domain_key,
            "target": explicit_target_facet if has_shared_domain else target_facet,
            "exclude": sorted(exclude_facets),
            "composite": two_tone_composite,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    policy_hash = hashlib.sha256(policy_payload.encode("utf-8")).hexdigest()[:16]

    # Fast exact-normalization deduplication (UTF-8 sorted)
    norm_groups: dict[str, list[str]] = defaultdict(list)
    for u in sorted(unique_values):
        nk = normalize_alias_key(u, strip_punctuation=True)
        norm_groups[nk].append(u)
    reps = sorted([vs[0] for vs in norm_groups.values()])

    if len(reps) == 1:
        members = sorted(unique_values)
        canon = _elect_canonical_name(members, freqs)
        return [{"canonicalName": canon, "members": members}], [], {"uniqueCount": len(members), "clusters": [[canon, members]]}, 0

    # Step 3.2.1: Cached Dual-View Context-Free Concept Card / Facet Decomposition
    cached_cards = await asyncio.to_thread(
        store.get_concept_cards,
        profile_id=profile_id,
        domain_key=domain_key,
        scope_key=scope_key,
        policy_hash=policy_hash,
    )
    facet_schema_cn = {
        "type": "json_schema",
        "json_schema": {
            "name": "facet_frame_cn",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "arity": {"type": "string", "enum": ["single", "multi"]},
                    "droppedModifiers": {"type": "array", "items": {"type": "string"}},
                    "corePivots": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    "canonicalCn": {"type": "string"},
                    "synonymsZh": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["arity", "droppedModifiers", "corePivots", "canonicalCn", "synonymsZh"],
                "additionalProperties": False,
            },
        },
    }
    facet_schema_en = {
        "type": "json_schema",
        "json_schema": {
            "name": "facet_frame_en",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "corePivots": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    "arity": {"type": "string", "enum": ["single", "multi"]},
                    "canonicalCn": {"type": "string"},
                    "droppedModifiers": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["corePivots", "arity", "canonicalCn", "droppedModifiers"],
                "additionalProperties": False,
            },
        },
    }

    comp_rule_cn = (
        "若该值是由两种或以上并列基础材质复合而成（如两种金属或两种材质拼接复合），`arity` 必须为 `multi`，并在 `corePivots` 列出全部基础材质（如 [\"material_a\", \"material_b\"]）；若只是单一基础材质（即使带纯度/镶嵌/镀层等修饰），`arity` 必须为 `single`。"
        if two_tone_composite
        else "`arity` 填 `single`（除非明确为两种并列基础概念复合）。"
    )
    comp_rule_en = (
        "If the value combines TWO OR MORE peer base substances (e.g. two-tone / dual-material composite), set `arity=\"multi\"` and list ALL base substances in `corePivots`. If it has ONE base substance (even with purity/coating/decoration qualifiers), set `arity=\"single\"`."
        if two_tone_composite
        else "Set `arity=\"single\"` unless two peer base concepts are combined."
    )

    prompt_cn = (
        f"你是电商属性语义卡片生成器，负责把属性「{label}」的取值拆解为标准概念卡片。\n"
        f"核心目标维度：{target_facet}\n"
        f"可折叠/剔除的非核心修饰维度（放入 droppedModifiers）：{excl_str}\n"
        f"{comp_rule_cn}\n"
        "规则：\n"
        "1. 先剔除上述非核心修饰词，用简洁通用小写英文下划线词输出 `corePivots`（行业同义词映射相同词）。\n"
        "2. 严禁混淆上位泛称与具体子类：如果原文未指明具体子类/颜色/动物来源，必须用 `_unspecified` 后缀，绝不可猜成具体子类。\n"
        "3. `canonicalCn` 输出去掉非核心修饰后的简洁规范中文名；`synonymsZh` 列出 0-2 个与该词完全等价的常见行业中文同义叫法（严禁填上位词或下位子类）。\n"
        "仅返回严格 JSON。"
    )
    prompt_en = (
        f"You are an e-commerce semantic facet decomposer for attribute `{attr['code']}` ({label}).\n"
        f"Target core dimension: {target_facet}\n"
        f"Excluded non-identity modifiers to STRIP into `droppedModifiers`: {excl_str}\n"
        f"{comp_rule_en}\n"
        "Rules:\n"
        "1. First strip ALL modifiers covered by `excludeFacets`, then output concise canonical lowercase snake_case English concept pivot(s) in `corePivots`.\n"
        "2. NEVER collapse an underspecified parent term into a specific subtype — tag underspecified parents with `_unspecified`.\n"
        "3. Put the cleanest concise Chinese canonical name (without excluded modifiers) in `canonicalCn`.\n"
        "Return strict JSON only."
    )

    def _norm_pivots(raw_pivots: Any) -> tuple[str, ...]:
        if not isinstance(raw_pivots, list):
            return ()
        cleaned = []
        for p in raw_pivots:
            s = re.sub(r"[^a-z0-9_]+", "_", _nfkc_clean(p).lower()).strip("_")
            if s:
                cleaned.append(s)
        return tuple(sorted(set(cleaned)))

    frames: dict[str, dict[str, Any]] = {}
    uncached_reps: list[str] = []
    for r in reps:
        rk = normalize_alias_key(r, strip_punctuation=True)
        if rk in cached_cards and isinstance(cached_cards[rk], dict) and cached_cards[rk].get("corePivots"):
            c = dict(cached_cards[rk])
            c["corePivots"] = tuple(c.get("corePivots") or ())
            if c.get("identityKey") and isinstance(c["identityKey"], list) and len(c["identityKey"]) == 2:
                c["identityKey"] = (str(c["identityKey"][0]), tuple(c["identityKey"][1]))
            frames[r] = c
        else:
            uncached_reps.append(r)

    async def _decompose_one(term: str) -> tuple[str, dict[str, Any], int]:
        local_calls = 0

        async def _view(prompt: str, schema: dict[str, Any]) -> Any:
            nonlocal local_calls
            async with sem_primary:
                local_calls += 1
                res = await model_client.chat_completion(
                    static_system_prompt=prompt,
                    user_content=f"Value: {term}",
                    tier="default",
                    thinking=False,
                    expect_json=True,
                    max_completion_tokens_override=180,
                    response_format=schema,
                    temperature_override=0.0,
                )
                return res.parsedJson

        v_cn, v_en = await asyncio.gather(_view(prompt_cn, facet_schema_cn), _view(prompt_en, facet_schema_en), return_exceptions=True)
        for v_res in (v_cn, v_en):
            if isinstance(v_res, ModelReplayMissError):
                raise v_res
        d_cn = v_cn if isinstance(v_cn, dict) else {}
        d_en = v_en if isinstance(v_en, dict) else {}
        p_cn = _norm_pivots(d_cn.get("corePivots"))
        p_en = _norm_pivots(d_en.get("corePivots"))
        a_cn = str(d_cn.get("arity") or "single")
        a_en = str(d_en.get("arity") or "single")

        stable = bool(p_cn and p_cn == p_en and a_cn == a_en)
        arity_stable = a_cn == a_en
        chosen_pivots = p_cn or p_en or (normalize_alias_key(term, strip_punctuation=True),)
        dropped_mods = list(d_cn.get("droppedModifiers") or d_en.get("droppedModifiers") or [])
        canon_cn = _nfkc_clean(d_cn.get("canonicalCn") or d_en.get("canonicalCn") or term)
        syns_zh = [_nfkc_clean(x) for x in (d_cn.get("synonymsZh") or []) if _nfkc_clean(x)][:3]
        is_clean = len(dropped_mods) == 0
        return term, {
            "arity": a_cn if arity_stable else "uncertain",
            "arityStable": arity_stable,
            "corePivots": chosen_pivots,
            "identityKey": (a_cn, chosen_pivots) if stable else None,
            "stable": stable,
            "canonicalCn": canon_cn,
            "synonymsZh": syns_zh,
            "droppedModifiers": dropped_mods,
            "isCleanCore": is_clean,
        }, local_calls

    if uncached_reps:
        frame_results = await asyncio.gather(*[_decompose_one(r) for r in uncached_reps])
        new_cards_to_save: dict[str, dict[str, Any]] = {}
        for term, fr, calls in frame_results:
            llm_calls += calls
            frames[term] = fr
            tk = normalize_alias_key(term, strip_punctuation=True)
            savable = dict(fr)
            savable["corePivots"] = list(fr["corePivots"])
            if fr["identityKey"] is not None:
                savable["identityKey"] = [fr["identityKey"][0], list(fr["identityKey"][1])]
            new_cards_to_save[tk] = savable
        await asyncio.to_thread(
            store.upsert_concept_cards,
            profile_id=profile_id,
            domain_key=domain_key,
            scope_key=scope_key,
            policy_hash=policy_hash,
            cards=new_cards_to_save,
        )

    # Build constrained union-find over representatives
    uf = _ConstrainedUnionFind(reps)

    # Hard Must-Not-Link Arity Barrier (single vs multi NEVER merge!)
    if two_tone_composite:
        for i, r1 in enumerate(reps):
            a1 = frames[r1]["arity"]
            if a1 not in ("single", "multi"):
                continue
            for r2 in reps[i + 1:]:
                a2 = frames[r2]["arity"]
                if a2 in ("single", "multi") and a1 != a2:
                    uf.add_cannot_link(r1, r2)

    # Step 3.2.2: Zero-Embedding Multi-Channel Symmetric Candidate Blocking (NO 80-group ceiling!)
    candidate_pairs_set = _build_zero_embedding_candidate_pairs(reps, frames)

    # Small-partition symmetric pivot consolidation (<= 40 reps) catches unusual zero-char-overlap paraphrases
    if 2 <= len(reps) <= 40:
        head_labels = {
            h: f"{h} [arity={frames[h]['arity']}, pivots={','.join(frames[h]['corePivots'])}]"
            for h in reps
        }
        pivot_schema = {
            "type": "json_schema",
            "json_schema": {
                "name": "pivot_consolidation",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "mergeGroups": {
                            "type": "array",
                            "items": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                        },
                    },
                    "required": ["mergeGroups"],
                    "additionalProperties": False,
                },
            },
        }
        pivot_sys = (
            f"You are an ontology candidate proposer for attribute `{attr['code']}` ({label}).\n"
            f"Target core concept: {target_facet}\n"
            f"Excluded modifiers (ignore these differences): {excl_str}\n"
            "List `mergeGroups` of terms that denote the EXACT SAME core value (ignoring `excludeFacets`).\n"
            "Rules:\n"
            "1. Propose true synonyms, shorthand-vs-full names, industry equivalents, and excluded-modifier variants.\n"
            "2. NEVER pair single-substance (`arity=single`) with multi-substance (`arity=multi`), and NEVER pair a generic parent with a specific subtype.\n"
            "3. Use the exact string before `[arity=...]`. If none, return `{\"mergeGroups\": []}`."
        )

        async def _consolidate_order(ordered_heads: list[str]) -> set[tuple[str, str]]:
            nonlocal llm_calls
            listing = "\n".join(f"- {head_labels[h]}" for h in ordered_heads)
            try:
                async with sem_primary:
                    llm_calls += 1
                    res = await model_client.chat_completion(
                        static_system_prompt=pivot_sys,
                        user_content=f"Candidate terms:\n{listing}",
                        tier="default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=500,
                        response_format=pivot_schema,
                        temperature_override=0.0,
                    )
                data = res.parsedJson if isinstance(res.parsedJson, dict) else {}
                out_p: set[tuple[str, str]] = set()
                valid_set = set(ordered_heads)
                for grp in (data.get("mergeGroups") or []):
                    if not isinstance(grp, list):
                        continue
                    valid_m = sorted({str(x).strip() for x in grp if str(x).strip() in valid_set})
                    for i, a in enumerate(valid_m):
                        for b in valid_m[i + 1:]:
                            out_p.add((a, b))
                return out_p
            except ModelReplayMissError:
                raise
            except Exception:
                return set()

        fwd_p, rev_p = await asyncio.gather(_consolidate_order(reps), _consolidate_order(list(reversed(reps))))
        candidate_pairs_set |= (fwd_p | rev_p)

    # Filter out pairs already blocked by arity barrier and normalize ordering (a < b UTF-8)
    candidate_pairs = sorted({
        (a, b) if a < b else (b, a)
        for a, b in candidate_pairs_set
        if a != b and uf.can_merge(a, b)
    })

    # Step 3.2.3: Architecture Solution #2 — Counterexample Witness Probe (Cached in pi_semantic_edges with UNSURE TTL!)
    cached_edges = await asyncio.to_thread(
        store.get_semantic_edges,
        profile_id=profile_id,
        domain_key=domain_key,
        scope_key=scope_key,
        policy_hash=policy_hash,
        unsure_ttl_sec=300,
    )
    pair_relations: dict[tuple[str, str], dict[str, Any]] = {}
    uncached_pairs: list[tuple[str, str]] = []
    for a, b in candidate_pairs:
        ka, kb = normalize_alias_key(a, strip_punctuation=True), normalize_alias_key(b, strip_punctuation=True)
        ek = (ka, kb) if ka < kb else (kb, ka)
        if ek in cached_edges:
            ce = cached_edges[ek]
            rel = ce["relation"]
            if ka > kb:
                if rel == "LEFT_SUBTYPE_OF_RIGHT":
                    rel = "RIGHT_SUBTYPE_OF_LEFT"
                elif rel == "RIGHT_SUBTYPE_OF_LEFT":
                    rel = "LEFT_SUBTYPE_OF_RIGHT"
            pair_relations[(a, b)] = {
                "relation": rel,
                "broaderKey": ce.get("broaderKey") or "",
                "witnessText": ce.get("witnessText") or "",
                "cached": True,
                "detail": ce.get("detail") or {},
            }
        else:
            uncached_pairs.append((a, b))

    # Hard per-call uncached probe budget guard (protects large cold-start spikes from holding locks forever)
    max_new_probes = 160
    deferred_pairs: list[tuple[str, str]] = []
    if len(uncached_pairs) > max_new_probes:
        # Prioritize pairs sharing concept-card identity/canonical/synonym keys, then substring, deterministically
        def _pair_priority(pair: tuple[str, str]) -> tuple[int, str, str]:
            pa, pb = pair
            fa, fb = frames.get(pa) or {}, frames.get(pb) or {}
            same_ik = 0 if (fa.get("identityKey") is not None and fa.get("identityKey") == fb.get("identityKey")) else 1
            nka, nkb = normalize_alias_key(pa, strip_punctuation=True), normalize_alias_key(pb, strip_punctuation=True)
            is_sub = 0 if (min(len(nka), len(nkb)) >= 2 and (nka in nkb or nkb in nka)) else 1
            return (same_ik, is_sub, pa, pb)

        uncached_pairs.sort(key=_pair_priority)
        deferred_pairs = uncached_pairs[max_new_probes:]
        uncached_pairs = uncached_pairs[:max_new_probes]
        for a, b in deferred_pairs:
            pair_relations[(a, b)] = {
                "relation": "UNSURE",
                "broaderKey": "",
                "witnessText": "",
                "cached": False,
                "detail": {"deferredByBudget": True},
            }

    if uncached_pairs:
        probe_schema = {
            "type": "json_schema",
            "json_schema": {
                "name": "counterexample_probe",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "witness": {"type": "string"},
                        "hasCounterexample": {"type": "boolean"},
                    },
                    "required": ["witness", "hasCounterexample"],
                    "additionalProperties": False,
                },
            },
        }
        probe_domain_hdr = (
            f"共享词汇域「{domain_key}」" if has_shared_domain else f"属性「{label}」（{attr['code']}）"
        )
        probe_sys = (
            f"你是{probe_domain_hdr}的严谨反例见证专家。\n"
            f"核心判别维度：{target_facet}\n"
            f"允许折叠忽略的非核心修饰差异（仅在此列出的差异不构成反例）：{excl_str}\n"
            "任务：判断是否存在真实商品，其该属性可以准确描述为「X」，但描述为「Y」是错误或不准确的。\n"
            "严格规则：\n"
            "1. 如果「X」是未指明细分种类的上位泛称，而「Y」是具体细分子类（例如泛称包含不属于「Y」的其他并列子类），则一定存在反例：请先在 `witness` 中写出具体反例子类名称，并设 `hasCounterexample=true`。\n"
            "2. 如果二者属于不同基础物质、不同核心类别，或一个是单材质而另一个是双材质复合，则一定存在反例：写出反例并设 `hasCounterexample=true`。\n"
            "3. 如果所有属于「X」的商品（忽略上面列出的允许折叠修饰后）都完全可以准确描述为「Y」（例如行业同义词、简称与全称、或「X」本身是「Y」的真子集），则设 `witness=\"\"` 且 `hasCounterexample=false`。\n"
            "仅返回严格 JSON。"
        )
        has_sec = bool(use_secondary_critic and model_client.has_secondary_model())

        async def _probe_pair(a: str, b: str) -> tuple[str, str, dict[str, Any]]:
            nonlocal llm_calls

            async def _ask_dir(x: str, y: str, tier: str) -> Any:
                nonlocal llm_calls
                t_sem = sem_secondary if tier == "secondary" else sem_primary
                async with t_sem:
                    llm_calls += 1
                    res = await model_client.chat_completion(
                        static_system_prompt=probe_sys,
                        user_content=f"X: {x}\nY: {y}\n问：是否存在真实商品，其该属性可准确描述为「{x}」，但描述为「{y}」是错误的？",
                        tier="advanced" if tier == "secondary" else "default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=120,
                        response_format=probe_schema,
                        temperature_override=0.0,
                    )
                    return res.parsedJson

            tasks: list[Any] = [_ask_dir(a, b, "primary"), _ask_dir(b, a, "primary")]
            if has_sec:
                tasks.extend([_ask_dir(a, b, "secondary"), _ask_dir(b, a, "secondary")])
            outs = await asyncio.gather(*tasks, return_exceptions=True)
            for out in outs:
                if isinstance(out, ModelReplayMissError):
                    raise out

            def _read_flag(obj: Any) -> tuple[bool | None, str]:
                if not isinstance(obj, dict) or "hasCounterexample" not in obj:
                    return None, ""
                v = obj.get("hasCounterexample")
                if not isinstance(v, bool):
                    return None, ""
                return v, _nfkc_clean(obj.get("witness") or "")

            p_ab, w_p_ab = _read_flag(outs[0])
            p_ba, w_p_ba = _read_flag(outs[1])
            s_ab, w_s_ab = _read_flag(outs[2]) if has_sec else (False, "")
            s_ba, w_s_ba = _read_flag(outs[3]) if has_sec else (False, "")

            # Strict Fail-Closed Rule: missing/errored verdicts NEVER default to False (accept)!
            if p_ab is None or p_ba is None or (has_sec and (s_ab is None or s_ba is None)):
                rel = "UNSURE"
                witness_txt = ""
                broader_k = ""
            else:
                ce_ab = bool(p_ab is True or (has_sec and s_ab is True))
                ce_ba = bool(p_ba is True or (has_sec and s_ba is True))
                w_ab = w_p_ab or w_s_ab
                w_ba = w_p_ba or w_s_ba
                ka = normalize_alias_key(a, strip_punctuation=True)
                kb = normalize_alias_key(b, strip_punctuation=True)
                broader_k = ""
                if not ce_ab and not ce_ba:
                    rel = "EQUIV"
                    witness_txt = ""
                    if ka and kb and ka != kb:
                        if ka in kb and len(ka) >= 2:
                            broader_k = ka
                        elif kb in ka and len(kb) >= 2:
                            broader_k = kb
                elif not ce_ab and ce_ba:
                    rel = "LEFT_SUBTYPE_OF_RIGHT"
                    witness_txt = w_ba
                    broader_k = kb
                elif ce_ab and not ce_ba:
                    rel = "RIGHT_SUBTYPE_OF_LEFT"
                    witness_txt = w_ab
                    broader_k = ka
                else:
                    rel = "DISJOINT"
                    witness_txt = "; ".join(x for x in (w_ab, w_ba) if x)

            detail = {
                "p_ab": outs[0] if isinstance(outs[0], dict) else {"error": str(outs[0])},
                "p_ba": outs[1] if isinstance(outs[1], dict) else {"error": str(outs[1])},
                "s_ab": (outs[2] if isinstance(outs[2], dict) else {"error": str(outs[2])}) if has_sec else None,
                "s_ba": (outs[3] if isinstance(outs[3], dict) else {"error": str(outs[3])}) if has_sec else None,
            }
            return a, b, {
                "relation": rel,
                "broaderKey": broader_k,
                "witnessText": witness_txt,
                "cached": False,
                "detail": detail,
            }

        probed = await asyncio.gather(*[_probe_pair(a, b) for a, b in uncached_pairs])
        edges_to_cache: list[dict[str, Any]] = []
        for a, b, info in probed:
            pair_relations[(a, b)] = info
            ka = normalize_alias_key(a, strip_punctuation=True)
            kb = normalize_alias_key(b, strip_punctuation=True)
            # Cache BOTH definitive verdicts AND transient UNSURE verdicts (UNSURE expires via TTL=300s!)
            if ka and kb and ka != kb:
                if ka < kb:
                    lk, rk, crel = ka, kb, info["relation"]
                else:
                    lk, rk = kb, ka
                    crel = info["relation"]
                    if crel == "LEFT_SUBTYPE_OF_RIGHT":
                        crel = "RIGHT_SUBTYPE_OF_LEFT"
                    elif crel == "RIGHT_SUBTYPE_OF_LEFT":
                        crel = "LEFT_SUBTYPE_OF_RIGHT"
                edges_to_cache.append({
                    "leftKey": lk,
                    "rightKey": rk,
                    "relation": crel,
                    "broaderKey": info["broaderKey"],
                    "witnessText": info["witnessText"],
                    "detail": info["detail"],
                })
        await asyncio.to_thread(
            store.upsert_semantic_edges,
            profile_id=profile_id,
            domain_key=domain_key,
            scope_key=scope_key,
            policy_hash=policy_hash,
            edges=edges_to_cache,
        )

    # Step 3.2.4: Fast O(E * deg) Indexed Fixed-Point Brother-Witness Monotone Veto
    sub_pairs: set[tuple[str, str]] = set()
    sub_children_of: dict[str, set[str]] = defaultdict(set)
    disjoint_of: dict[str, set[str]] = defaultdict(set)
    equiv_pairs: dict[tuple[str, str], dict[str, Any]] = {}

    for (a, b), info in sorted(pair_relations.items()):
        rel = info["relation"]
        if rel == "EQUIV":
            equiv_pairs[(a, b)] = info
        elif rel == "LEFT_SUBTYPE_OF_RIGHT":
            sub_pairs.add((a, b))
            sub_children_of[b].add(a)
        elif rel == "RIGHT_SUBTYPE_OF_LEFT":
            sub_pairs.add((b, a))
            sub_children_of[a].add(b)
        elif rel == "DISJOINT":
            disjoint_of[a].add(b)
            disjoint_of[b].add(a)

    changed_bw = True
    brother_vetoes: list[dict[str, str]] = []
    while changed_bw:
        changed_bw = False
        for (a, b) in sorted(list(equiv_pairs.keys())):
            witnesses_ab = (sub_children_of.get(b) or set()) & (disjoint_of.get(a) or set())
            if witnesses_ab:
                w = sorted(witnesses_ab)[0]
                del equiv_pairs[(a, b)]
                sub_pairs.add((a, b))
                sub_children_of[b].add(a)
                pair_relations[(a, b)]["relation"] = "LEFT_SUBTYPE_OF_RIGHT"
                brother_vetoes.append({"child": a, "parent": b, "witness": w})
                changed_bw = True
                continue
            witnesses_ba = (sub_children_of.get(a) or set()) & (disjoint_of.get(b) or set())
            if witnesses_ba:
                w = sorted(witnesses_ba)[0]
                del equiv_pairs[(a, b)]
                sub_pairs.add((b, a))
                sub_children_of[a].add(b)
                pair_relations[(a, b)]["relation"] = "RIGHT_SUBTYPE_OF_LEFT"
                brother_vetoes.append({"child": b, "parent": a, "witness": w})
                changed_bw = True

    # Apply hard CANNOT_LINK barriers for ALL non-EQUIV relations (SUB, DISJOINT, UNSURE)
    for (a, b), info in sorted(pair_relations.items()):
        if info["relation"] != "EQUIV":
            uf.add_cannot_link(a, b)

    # Merge ONLY surviving EQUIV edges deterministically, collecting narrower folded keys
    narrower_keys: set[str] = set()
    critic_events: list[dict[str, Any]] = []
    for (a, b), info in sorted(pair_relations.items()):
        rel = info["relation"]
        accepted = False
        if rel == "EQUIV" and (a, b) in equiv_pairs:
            accepted = uf.try_merge(a, b)
            if accepted and info.get("broaderKey"):
                bk = info["broaderKey"]
                ka = normalize_alias_key(a, strip_punctuation=True)
                kb = normalize_alias_key(b, strip_punctuation=True)
                if bk == ka and kb != ka:
                    narrower_keys.add(kb)
                elif bk == kb and ka != kb:
                    narrower_keys.add(ka)
        critic_events.append({
            "a": a,
            "b": b,
            "relation": rel,
            "accepted": accepted,
            "witness": info.get("witnessText") or "",
            "cached": bool(info.get("cached")),
        })

    # Expand exact-norm groups back into full clusters and elect deterministic canonical names
    final_clusters: list[dict[str, Any]] = []
    rep_to_canon: dict[str, str] = {}
    for rep_cluster in uf.clusters():
        all_members: list[str] = []
        expanded_frames: dict[str, dict[str, Any]] = {}
        for r in rep_cluster:
            nk = normalize_alias_key(r, strip_punctuation=True)
            for m in norm_groups[nk]:
                all_members.append(m)
                expanded_frames[m] = frames[r]
        all_members = sorted(set(all_members))
        canon = _elect_canonical_name(
            all_members,
            freqs,
            expanded_frames,
            prefer_cjk=True,
            narrower_keys=narrower_keys,
        )
        for r in rep_cluster:
            rep_to_canon[r] = canon
        final_clusters.append({"canonicalName": canon, "members": all_members})

    subtype_canon_edges: list[tuple[str, str]] = sorted({
        (rep_to_canon[ch], rep_to_canon[pa])
        for ch, pa in sub_pairs
        if ch in rep_to_canon and pa in rep_to_canon and rep_to_canon[ch] != rep_to_canon[pa]
    })

    final_clusters.sort(key=lambda c: c["canonicalName"])
    trace = {
        "domainKey": domain_key,
        "uniqueCount": len(unique_values),
        "repCount": len(reps),
        "candidatePairCount": len(candidate_pairs),
        "brotherVetoes": brother_vetoes,
        "subtypeEdges": [list(e) for e in subtype_canon_edges],
        "criticEvents": critic_events,
        "clusters": [[c["canonicalName"], c["members"]] for c in final_clusters],
    }
    return final_clusters, subtype_canon_edges, trace, llm_calls


async def _canonicalize_entity_scope(
    *,
    store: ProductIntelStore,
    profile_id: str,
    model_client: ModelClient,
    sem: asyncio.Semaphore,
    attr: dict[str, Any],
    scope_key: str,
    scope_label: str,
    unique_values: list[str],
    freqs: Counter[str],
    bilingual_pairs: list[tuple[str, str]],
    model_code_pivots: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
    """Zero-embedding entity canonicalizer: Corpus Pivots + Cached Formal Concept Cards (handles nicknames!) + Containment."""
    if not unique_values:
        return [], {"uniqueCount": 0, "clusters": []}, 0

    gcfg = attr.get("groupingConfig") or {}
    strip_sfx = [str(x) for x in (gcfg.get("stripSuffixes") or []) if str(x)]
    is_scoped = bool(scope_key or scope_label)
    label = attr.get("label") or attr["code"]
    domain_key = f"entity:{attr['code']}"
    policy_hash = hashlib.sha256(f"entity_v3:{attr['code']}:{scope_key}".encode("utf-8")).hexdigest()[:16]
    llm_calls = 0

    # Step 3.3.1: Same-script deterministic normalization (case-fold + safe suffix strip)
    norm_groups: dict[str, list[str]] = defaultdict(list)
    for u in sorted(unique_values):
        stripped = _strip_entity_suffixes(u, strip_sfx) if strip_sfx else u
        nk = normalize_alias_key(stripped, strip_punctuation=True) or normalize_alias_key(u, strip_punctuation=True)
        norm_groups[nk].append(u)
    reps = sorted([vs[0] for vs in norm_groups.values()])
    nk_to_rep = {nk: vs[0] for nk, vs in norm_groups.items()}

    if len(reps) == 1:
        members = sorted(unique_values)
        canon = _elect_canonical_name(members, freqs, prefer_cjk=True)
        return [{"canonicalName": canon, "members": members}], {"uniqueCount": len(members), "clusters": [[canon, members]]}, 0

    uf = _ConstrainedUnionFind(reps)
    pivot_links: list[dict[str, Any]] = []

    # Step 3.3.2: Corpus Ground-Truth Evidence — Intra-item bilingual witnesses
    for lat, cjk in bilingual_pairs:
        nk_l = normalize_alias_key(_strip_entity_suffixes(lat, strip_sfx), strip_punctuation=True)
        nk_c = normalize_alias_key(_strip_entity_suffixes(cjk, strip_sfx), strip_punctuation=True)
        if nk_l in nk_to_rep and nk_c in nk_to_rep and nk_to_rep[nk_l] != nk_to_rep[nk_c]:
            uf.try_merge(nk_to_rep[nk_l], nk_to_rep[nk_c])
            pivot_links.append({"source": "intra_item_bilingual", "a": nk_to_rep[nk_l], "b": nk_to_rep[nk_c]})

    # Step 3.3.3: Corpus Ground-Truth Evidence — Cross-item exact identifier pivots
    rep_prefixes: dict[str, set[str]] = defaultdict(set)
    for u, pfxs in model_code_pivots.items():
        nk = normalize_alias_key(_strip_entity_suffixes(u, strip_sfx), strip_punctuation=True)
        if nk in nk_to_rep:
            rep_prefixes[nk_to_rep[nk]] |= pfxs

    for i, r1 in enumerate(reps):
        p1 = rep_prefixes.get(r1) or set()
        if not p1:
            continue
        for r2 in reps[i + 1:]:
            p2 = rep_prefixes.get(r2) or set()
            if p1 & p2:
                uf.try_merge(r1, r2)
                pivot_links.append({"source": "model_code_pivot", "a": r1, "b": r2, "shared": sorted(p1 & p2)})

    # Step 3.3.4: Cached Zero-Embedding Formal Concept Cards (keyed by immutable scope_key; prompt uses display scope_label!)
    scope_desc = f" under parent `{scope_label}`" if scope_label else ""
    cached_cards = await asyncio.to_thread(
        store.get_concept_cards,
        profile_id=profile_id,
        domain_key=domain_key,
        scope_key=scope_key,
        policy_hash=policy_hash,
    )
    know_schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "independent_bilingual_recall",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "officialChinese": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "officialEnglish": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "isNicknameOrAlias": {"type": "boolean"},
                },
                "required": ["officialChinese", "officialEnglish", "isNicknameOrAlias"],
                "additionalProperties": False,
            },
        },
    }
    know_sys = (
        f"You are an independent encyclopedia reference for `{attr['code']}` ({label}){scope_desc}.\n"
        "Given ONE entity name (which may be an official name, a bilingual variant, or a well-known colloquial nickname/slang), "
        "state its exact official Chinese name and exact official English/Latin name if widely known with high certainty; "
        "set `isNicknameOrAlias=true` ONLY if the input is an informal nickname/slang rather than an official name. "
        "If uncertain, return null for the unknown field. Never guess sibling lines. Return strict JSON only."
    )

    entity_cards: dict[str, dict[str, Any]] = {}
    uncached_ent_reps: list[str] = []
    for r in reps:
        rk = normalize_alias_key(_strip_entity_suffixes(r, strip_sfx), strip_punctuation=True) or normalize_alias_key(r, strip_punctuation=True)
        if rk in cached_cards:
            entity_cards[r] = cached_cards[rk]
        else:
            uncached_ent_reps.append(r)

    async def _recall_entity_card(name: str) -> tuple[str, dict[str, Any]]:
        nonlocal llm_calls
        try:
            async with sem:
                llm_calls += 1
                res = await model_client.chat_completion(
                    static_system_prompt=know_sys,
                    user_content=f"Entity name: {name}",
                    tier="default",
                    thinking=False,
                    expect_json=True,
                    max_completion_tokens_override=120,
                    response_format=know_schema,
                    temperature_override=0.0,
                )
            d = res.parsedJson if isinstance(res.parsedJson, dict) else {}
            return name, {
                "officialChinese": _nfkc_clean(d.get("officialChinese") or "") or None,
                "officialEnglish": _nfkc_clean(d.get("officialEnglish") or "") or None,
                "isNicknameOrAlias": bool(d.get("isNicknameOrAlias", False)),
            }
        except ModelReplayMissError:
            raise
        except Exception:
            return name, {"officialChinese": None, "officialEnglish": None, "isNicknameOrAlias": False}

    if uncached_ent_reps:
        recalled = await asyncio.gather(*[_recall_entity_card(r) for r in uncached_ent_reps])
        to_save: dict[str, dict[str, Any]] = {}
        for r, card in recalled:
            entity_cards[r] = card
            rk = normalize_alias_key(_strip_entity_suffixes(r, strip_sfx), strip_punctuation=True) or normalize_alias_key(r, strip_punctuation=True)
            to_save[rk] = card
        await asyncio.to_thread(
            store.upsert_concept_cards,
            profile_id=profile_id,
            domain_key=domain_key,
            scope_key=scope_key,
            policy_hash=policy_hash,
            cards=to_save,
        )

    # Zero-embedding Formal-Key Inverted Index: matches nicknames + bilingual names in O(N) across 5,000+ entities!
    formal_buckets: dict[str, list[str]] = defaultdict(list)
    for r in reps:
        c = entity_cards.get(r) or {}
        rk = normalize_alias_key(_strip_entity_suffixes(r, strip_sfx), strip_punctuation=True)
        cn = normalize_alias_key(_strip_entity_suffixes(str(c.get("officialChinese") or ""), strip_sfx), strip_punctuation=True)
        en = normalize_alias_key(_strip_entity_suffixes(str(c.get("officialEnglish") or ""), strip_sfx), strip_punctuation=True)
        if cn and len(cn) >= 2:
            formal_buckets[f"cn:{cn}"].append(r)
        if en and len(en) >= 2:
            formal_buckets[f"en:{en}"].append(r)
        if rk and len(rk) >= 2:
            if _script_kind(r) == "cjk":
                formal_buckets[f"cn:{rk}"].append(r)
            elif _script_kind(r) == "latin":
                formal_buckets[f"en:{rk}"].append(r)

    slate_events: list[dict[str, Any]] = []
    for fkey in sorted(formal_buckets.keys()):
        members_b = sorted(set(formal_buckets[fkey]))
        if len(members_b) < 2:
            continue
        for i, a in enumerate(members_b):
            for b in members_b[i + 1:]:
                if uf.find(a) == uf.find(b):
                    continue
                pa, pb = rep_prefixes.get(a) or set(), rep_prefixes.get(b) or set()
                if len(pa) >= 2 and len(pb) >= 2 and not (pa & pb):
                    slate_events.append({"a": a, "b": b, "accepted": False, "reason": "disjoint_model_code_families"})
                    continue
                ca, cb = entity_cards.get(a) or {}, entity_cards.get(b) or {}
                nka = normalize_alias_key(_strip_entity_suffixes(a, strip_sfx), strip_punctuation=True)
                nkb = normalize_alias_key(_strip_entity_suffixes(b, strip_sfx), strip_punctuation=True)
                cn_a = normalize_alias_key(_strip_entity_suffixes(str(ca.get("officialChinese") or ""), strip_sfx), strip_punctuation=True)
                en_a = normalize_alias_key(_strip_entity_suffixes(str(ca.get("officialEnglish") or ""), strip_sfx), strip_punctuation=True)
                cn_b = normalize_alias_key(_strip_entity_suffixes(str(cb.get("officialChinese") or ""), strip_sfx), strip_punctuation=True)
                en_b = normalize_alias_key(_strip_entity_suffixes(str(cb.get("officialEnglish") or ""), strip_sfx), strip_punctuation=True)

                a_points_b = bool((cn_a and cn_a == nkb) or (en_a and en_a == nkb))
                b_points_a = bool((cn_b and cn_b == nka) or (en_b and en_b == nka))
                same_official_pair = bool((cn_a and cn_b and cn_a == cn_b) and (en_a and en_b and en_a == en_b))
                nickname_to_official = bool(
                    (ca.get("isNicknameOrAlias") and a_points_b)
                    or (cb.get("isNicknameOrAlias") and b_points_a)
                )
                if is_scoped:
                    ok = (a_points_b and b_points_a) or same_official_pair or nickname_to_official
                else:
                    ok = a_points_b or b_points_a or same_official_pair or nickname_to_official
                if ok:
                    uf.try_merge(a, b)
                    slate_events.append({"a": a, "b": b, "accepted": True, "source": "formal_concept_card", "key": fkey})

    # Step 3.3.5: Mixed-script bilingual combo containment (NO 60-term ceiling!)
    cur_clusters = uf.clusters()
    heads = [c[0] for c in cur_clusters]
    head_nks = {h: normalize_alias_key(_strip_entity_suffixes(h, strip_sfx), strip_punctuation=True) for h in heads}
    mixed_heads = [h for h in heads if _script_kind(h) == "mixed" and len(head_nks[h]) >= 4]
    if mixed_heads:
        for mh in mixed_heads:
            nk_m = head_nks[mh]
            for other in heads:
                if other == mh or uf.find(mh) == uf.find(other):
                    continue
                nk_o = head_nks[other]
                if len(nk_o) >= 2 and nk_o in nk_m:
                    uf.try_merge(mh, other)

    final_clusters: list[dict[str, Any]] = []
    for rep_cluster in uf.clusters():
        all_members: list[str] = []
        expanded_frames: dict[str, dict[str, Any]] = {}
        for r in rep_cluster:
            nk = normalize_alias_key(_strip_entity_suffixes(r, strip_sfx), strip_punctuation=True) or normalize_alias_key(r, strip_punctuation=True)
            for m in norm_groups[nk]:
                all_members.append(m)
                expanded_frames[m] = entity_cards.get(r) or {}
        all_members = sorted(set(all_members))
        canon = _elect_canonical_name(all_members, freqs, expanded_frames, prefer_cjk=True)
        final_clusters.append({"canonicalName": canon, "members": all_members})

    final_clusters.sort(key=lambda c: c["canonicalName"])
    trace = {
        "scope": scope_label,
        "uniqueCount": len(unique_values),
        "pivotLinks": pivot_links,
        "slateEvents": slate_events,
        "clusters": [[c["canonicalName"], c["members"]] for c in final_clusters],
    }
    return final_clusters, trace, llm_calls


# ==============================================================================
# Top-Level Two-Phase Batch Orchestrator (v3)
# ==============================================================================


async def run_batch_v3(
    *,
    store: ProductIntelStore,
    model_client: ModelClient,
    profile: dict[str, Any],
    records: list[dict[str, Any]],
    concurrency: int = 16,
    persist_result: bool = True,
    use_secondary: bool = True,
    profile_lock: asyncio.Lock | None = None,
    include_timing_ms: bool | None = None,
) -> dict[str, Any]:
    """Execute full Two-Phase Concurrent, Order-Invariant Extraction & Cold-Start Canonicalization."""
    emit_timing_ms = (
        bool(include_timing_ms)
        if include_timing_ms is not None
        else os.environ.get(ENV_INCLUDE_TIMING_MS, "").strip().lower() in ("1", "true", "yes", "on")
    )
    t_start = time.perf_counter()
    cpu_start = time.process_time()
    profile_id = profile["id"]
    profile_version = int(profile["version"])
    tree = await asyncio.to_thread(store.get_profile_tree, profile_id)
    root_node = tree["root"]
    image_budget = (model_client.settings or {}).get("imageBudget") or {}

    sem_primary = asyncio.Semaphore(max(1, int(concurrency)))
    sem_secondary = asyncio.Semaphore(max(1, int(concurrency)))
    http_client = httpx.AsyncClient(
        timeout=20.0,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
    )

    # Pre-index root & child nodes + preset route anchors + child spec sourceFieldHints (Path 3 CPU evidence)
    def _node_route_info(
        node: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, set[str]]]:
        children = [c for c in (node.get("children") or []) if c.get("enabled", True)]
        if not children:
            return None, [], {}, {}
        route_code = str(children[0].get("routeAttrCode") or "").strip()
        own_attrs = [a for a in (node.get("attributes") or []) if a.get("enabled", True)]
        route_attr = next((a for a in own_attrs if a["code"] == route_code), None)
        anchors: list[dict[str, Any]] = []
        anchor_to_child: dict[str, dict[str, Any]] = {}
        anchor_child_spec_hints: dict[str, set[str]] = {}
        # Declaratively exclude fields belonging to root/entity/code attributes rather than hardcoding dataset columns
        root_and_id_fields: set[str] = set()
        for ra in own_attrs:
            for fk in (ra.get("sourceFieldHints") or []):
                sf = str(fk).strip()
                if sf:
                    root_and_id_fields.add(sf)
        for ch in children:
            gid = str(ch.get("routeGroupId") or "").strip()
            gobj = store.resolve_group_redirect(gid) if gid else None
            cname = str((gobj or {}).get("canonicalName") or ch.get("routeGroupName") or ch.get("name") or "").strip()
            if not cname:
                continue
            anchors.append({
                "groupId": (gobj or {}).get("id") or gid,
                "groupCode": (gobj or {}).get("groupCode") or "",
                "canonicalName": cname,
                "nodeId": ch["id"],
                "nodeName": ch.get("name") or cname,
                "description": ch.get("description") or "",
            })
            anchor_to_child[cname] = ch
            spec_fields: set[str] = set()
            for ca in (ch.get("attributes") or []):
                if not ca.get("enabled", True):
                    continue
                if resolve_archetype(ca) in ("entity", "code"):
                    continue
                for fk in (ca.get("sourceFieldHints") or []):
                    sf = str(fk).strip()
                    if sf and sf not in root_and_id_fields:
                        spec_fields.add(sf)
            anchor_child_spec_hints[cname] = spec_fields
        return route_attr, anchors, anchor_to_child, anchor_child_spec_hints

    # ------------------------------------------------------------------
    # PHASE 1 & 2: Concurrent Stateless Per-Item Extraction + Visual ROI
    # ------------------------------------------------------------------
    async def _process_one_item(idx: int, rec: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        raw_item = rec.get("item") if isinstance(rec.get("item"), dict) else None
        text = str(rec.get("text") or "").strip()
        images = [str(u).strip() for u in (rec.get("images") or []) if str(u or "").strip()]
        product_text = _flatten_product_text(text, raw_item)

        item_calls = 0
        matched_path: list[dict[str, Any]] = [{"nodeId": root_node["id"], "name": root_node["name"], "depth": 0}]
        extracted_attrs: dict[str, dict[str, Any]] = {}
        route_traces: list[dict[str, Any]] = []
        extract_traces: dict[str, Any] = {}
        visual_trace: dict[str, Any] = {"triggered": False, "perAttr": {}}
        active_attr_defs: dict[str, dict[str, Any]] = {}
        item_error: str | None = None

        try:
            cur_node = root_node
            depth = 0
            while cur_node is not None and depth < 8:
                own_attrs = [a for a in (cur_node.get("attributes") or []) if a.get("enabled", True)]
                route_attr, anchors, anchor_to_child, anchor_child_spec_hints = _node_route_info(cur_node)
                non_route_attrs = [a for a in own_attrs if not route_attr or a["code"] != route_attr["code"]]

                # Extract non-route attributes of current node (1 pass + structured recovery)
                if non_route_attrs:
                    for a in non_route_attrs:
                        active_attr_defs[a["code"]] = a
                    node_ext, ext_tr, calls = await _extract_node_attributes_v3(
                        model_client=model_client,
                        sem_primary=sem_primary,
                        sem_secondary=sem_secondary,
                        attrs=non_route_attrs,
                        product_text=product_text,
                        raw_item=raw_item,
                        use_secondary_shadow=use_secondary,
                    )
                    item_calls += calls
                    extracted_attrs.update(node_ext)
                    extract_traces[cur_node["id"]] = ext_tr
                    if ext_tr.get("primaryError") and all(v.get("status") != "ok" for v in node_ext.values()):
                        item_error = f"extraction_failed:{ext_tr['primaryError']}"
                        break

                    # Stage 2: ROI-grounded visual supplement for missing visual attributes on this node
                    node_ext_vis, vtr, vcalls = await _supplement_visual_v3(
                        model_client=model_client,
                        sem_primary=sem_primary,
                        sem_secondary=sem_secondary,
                        http_client=http_client,
                        attrs=non_route_attrs,
                        extracted=node_ext,
                        images=images,
                        image_budget=image_budget,
                        product_text=product_text,
                        use_secondary=use_secondary,
                    )
                    item_calls += vcalls
                    extracted_attrs.update(node_ext_vis)
                    if vtr.get("triggered"):
                        visual_trace = vtr

                # Route to child node if this node has route anchors
                if route_attr and anchors:
                    active_attr_defs[route_attr["code"]] = route_attr
                    dec, rtr, rcalls = await _classify_route_node_v3(
                        model_client=model_client,
                        sem_primary=sem_primary,
                        sem_secondary=sem_secondary,
                        node=cur_node,
                        route_attr=route_attr,
                        anchors=anchors,
                        anchor_child_spec_hints=anchor_child_spec_hints,
                        product_text=product_text,
                        raw_item=raw_item,
                        images=images,
                        http_client=http_client,
                        image_budget=image_budget,
                        use_secondary=use_secondary,
                    )
                    item_calls += rcalls
                    route_traces.append({"nodeId": cur_node["id"], "attrCode": route_attr["code"], **rtr})
                    # Fail-Closed: route execution errors NEVER turn into `other` or `succeeded`!
                    if dec.get("relation") == "error" or dec.get("routeError"):
                        item_error = f"route_failed:{dec.get('routeError') or 'upstream_error'}"
                        break
                    matched_anchor = dec.get("matchedAnchor")
                    if matched_anchor and matched_anchor in anchor_to_child:
                        aobj = dec["anchorObj"]
                        extracted_attrs[route_attr["code"]] = {
                            "status": "ok",
                            "value": matched_anchor,
                            "values": [matched_anchor],
                            "source": "image" if rtr.get("visualEscalated") else "text",
                            "presetGroup": aobj,
                        }
                        child = anchor_to_child[matched_anchor]
                        depth += 1
                        matched_path.append({
                            "nodeId": child["id"],
                            "name": child["name"],
                            "depth": depth,
                            "routeAttrCode": route_attr["code"],
                            "routeGroupId": aobj["groupId"],
                            "routeGroupName": matched_anchor,
                        })
                        cur_node = child
                        continue
                    else:
                        sale_obj = dec.get("saleObject") or "其他"
                        extracted_attrs[route_attr["code"]] = {
                            "status": "ok",
                            "value": sale_obj,
                            "values": [sale_obj],
                            "source": "image" if rtr.get("visualEscalated") else "text",
                            "nonAnchorRoute": True,
                        }
                        break
                else:
                    break
        except Exception as exc:
            item_error = f"item_exception:{exc}"

        return {
            "index": idx,
            "recordId": rec.get("recordId") or rec.get("sourceRecordId"),
            "sourceDataset": rec.get("sourceDataset"),
            "text": text,
            "images": images,
            "rawItem": raw_item,
            "matchedNodePath": matched_path,
            "extracted": extracted_attrs,
            "activeAttrDefs": active_attr_defs,
            "routeTraces": route_traces,
            "extractTraces": extract_traces,
            "visualTrace": visual_trace,
            "llmCalls": item_calls,
            "extractElapsedSec": round(time.perf_counter() - t0, 3),
            "itemError": item_error,
        }

    try:
        evrs = await asyncio.gather(*[_process_one_item(i, r) for i, r in enumerate(records)])
    finally:
        await http_client.aclose()

    t_after_extract = time.perf_counter()
    cpu_after_extract = time.process_time()

    # ------------------------------------------------------------------
    # PHASE 3 & 4: Profile-Locked Corpus Reconciliation & Atomic Commit
    # (Phase 1/2 above ran completely lock-free for maximum GPU utilization!)
    # ------------------------------------------------------------------
    async def _run_phase3_and_4() -> dict[str, Any]:
        t_phase3_start = time.perf_counter()
        cpu_phase3_start = time.process_time()
        all_attr_defs: dict[str, dict[str, Any]] = {}
        for evr in evrs:
            if evr.get("itemError"):
                continue
            for code, adef in evr["activeAttrDefs"].items():
                all_attr_defs.setdefault(code, adef)

        # Topological order: unscoped attributes first (so `brand` resolves before scoped `series`!)
        attr_codes_sorted = sorted(
            all_attr_defs.keys(),
            key=lambda c: (1 if all_attr_defs[c].get("scopeAttrCodes") else 0, c),
        )

        canonical_lookup: dict[tuple[str, str, str], dict[str, Any]] = {}
        alias_id_lookup: dict[tuple[str, str, str], str] = {}
        canon_traces: dict[str, Any] = {}
        canon_llm_calls = 0

        dict_hit_count = 0
        new_groups_created = 0
        new_aliases_created = 0
        merged_groups_count = 0

        def _compute_item_scope(evr: dict[str, Any], scope_attrs: list[str]) -> tuple[str, str]:
            """Return `(immutable_scope_key, human_display_label)`.

            Uses immutable parent `groupCode` (e.g. `parent_attr:PARENT_0001`) for DB `scope_key` so renaming
            a parent entity (`AliasA` -> `CanonicalB`) NEVER splits child scopes!
            """
            if not scope_attrs:
                return "", ""
            key_parts: list[str] = []
            lbl_parts: list[str] = []
            for sa in scope_attrs:
                pslot = evr["extracted"].get(sa)
                if pslot and pslot.get("status") == "ok" and pslot.get("value"):
                    pval = _nfkc_clean(pslot["value"])
                    pg = canonical_lookup.get((sa, "", pval))
                    if pg and pg.get("groupCode"):
                        key_parts.append(f"{sa}:{pg['groupCode']}")
                        lbl_parts.append(str(pg.get("canonicalName") or pval))
                    else:
                        key_parts.append(f"{sa}:{pval}")
                        lbl_parts.append(pval)
            return "|".join(key_parts), " / ".join(lbl_parts)

        # Resolve route attributes first (binding preset anchor IDs cleanly & excluding merged tombstones!)
        route_codes = set()
        for evr in evrs:
            if evr.get("itemError"):
                continue
            for rt in evr["routeTraces"]:
                route_codes.add(rt["attrCode"])

        unscoped_codes = [c for c in attr_codes_sorted if not all_attr_defs[c].get("scopeAttrCodes") and c not in route_codes]
        scoped_codes = [c for c in attr_codes_sorted if all_attr_defs[c].get("scopeAttrCodes") and c not in route_codes]

        for rcode in sorted(route_codes):
            existing = await asyncio.to_thread(
                store.list_groups,
                profile_id=profile_id,
                attr_code=rcode,
                exclude_merged=True,
                include_aliases=True,
            )
            existing_alias_to_gid: dict[str, str] = {}
            for g in existing:
                gid = str(g["id"])
                existing_alias_to_gid[normalize_alias_key(g["canonicalName"], strip_punctuation=True)] = gid
                for al in (g.get("aliases") or []):
                    ra = str(al.get("rawAlias") or "").strip()
                    if ra:
                        existing_alias_to_gid[normalize_alias_key(ra, strip_punctuation=True)] = gid
                        alias_id_lookup[(rcode, "", ra)] = str(al["id"])

            non_preset_vals: list[str] = []
            for evr in evrs:
                if evr.get("itemError"):
                    continue
                slot = evr["extracted"].get(rcode)
                if not slot or slot.get("status") != "ok":
                    continue
                val = str(slot.get("value") or "").strip()
                if not val:
                    continue
                if slot.get("presetGroup"):
                    pg = slot["presetGroup"]
                    canonical_lookup[(rcode, "", val)] = {
                        "groupId": pg["groupId"],
                        "groupCode": pg.get("groupCode") or "",
                        "canonicalName": pg["canonicalName"],
                    }
                    if (rcode, "", val) not in alias_id_lookup:
                        try:
                            al_row = await asyncio.to_thread(
                                store.ensure_alias_row,
                                profile_id=profile_id,
                                attr_code=rcode,
                                group_id=pg["groupId"],
                                raw_alias=pg["canonicalName"],
                                scope_key="",
                                source="manual",
                            )
                            alias_id_lookup[(rcode, "", val)] = str(al_row["id"])
                        except Exception:
                            pass
                else:
                    non_preset_vals.append(val)

            if non_preset_vals:
                uniq_np = sorted(set(non_preset_vals))
                res_np = await asyncio.to_thread(
                    store.resolve_or_create_deterministic_groups_batch,
                    profile_id=profile_id,
                    attr_code=rcode,
                    scope_key="",
                    canonical_to_members={v: [v] for v in uniq_np},
                    alias_source="v3_canonicalizer",
                )
                new_groups_created += res_np["newGroups"]
                new_aliases_created += res_np["newAliases"]
                for v in uniq_np:
                    vnk = normalize_alias_key(v)
                    gobj = res_np["normToGroup"].get(vnk)
                    aid = res_np["normToAliasId"].get(vnk)
                    if gobj:
                        canonical_lookup[(rcode, "", v)] = {
                            "groupId": gobj["id"],
                            "groupCode": gobj["groupCode"],
                            "canonicalName": gobj["canonicalName"],
                        }
                    if aid:
                        alias_id_lookup[(rcode, "", v)] = aid

        async def _solve_attribute(code: str) -> tuple[str, dict[str, Any], int]:
            nonlocal dict_hit_count, new_groups_created, new_aliases_created, merged_groups_count
            adef = all_attr_defs[code]
            arch = resolve_archetype(adef)
            scope_attrs = [str(s) for s in (adef.get("scopeAttrCodes") or []) if str(s)]
            local_calls = 0

            scoped_freqs: dict[str, Counter[str]] = defaultdict(Counter)
            scope_labels: dict[str, str] = {}
            scoped_components: dict[str, dict[str, set[tuple[str, ...]]]] = defaultdict(lambda: defaultdict(set))
            scoped_bilingual: dict[str, list[tuple[str, str]]] = defaultdict(list)
            scoped_model_pivots: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

            for evr in evrs:
                if evr.get("itemError"):
                    continue
                slot = evr["extracted"].get(code)
                if not slot or slot.get("status") != "ok":
                    continue
                vals = slot.get("values") or ([slot["value"]] if slot.get("value") else [])
                vals = [_nfkc_clean(v) for v in vals if _nfkc_clean(v) and not _is_unknown_sentinel(v)]
                if not vals:
                    continue

                scope_key, scope_lbl = _compute_item_scope(evr, scope_attrs)
                scope_labels[scope_key] = scope_lbl

                for v in vals:
                    scoped_freqs[scope_key][v] += 1
                    comps = tuple(sorted(set(slot.get("components") or [])))
                    if comps:
                        scoped_components[scope_key][v].add(comps)
                    pivot_id_attrs = (adef.get("groupingConfig") or {}).get("pivotIdentifierAttrs") or []
                    if arch == "entity" and pivot_id_attrs:
                        for cc in pivot_id_attrs:
                            cslot = evr["extracted"].get(str(cc))
                            if cslot and cslot.get("status") == "ok" and cslot.get("value"):
                                calnum = re.sub(r"[^A-Z0-9]", "", str(cslot["value"]).upper())
                                if len(calnum) >= 5:
                                    scoped_model_pivots[scope_key][v].add(f"{cc}:{calnum}")

                if arch == "entity":
                    for etr in evr["extractTraces"].values():
                        bw = (etr.get("bilingualWitnesses") or {}).get(code) or []
                        for pair in bw:
                            if len(pair) == 2 and pair[0] and pair[1]:
                                scoped_bilingual[scope_key].append((pair[0], pair[1]))

            attr_trace: dict[str, Any] = {"archetype": arch, "scopes": {}}
            for sk in sorted(scoped_freqs.keys()):
                freqs = scoped_freqs[sk]
                uniq = sorted(freqs.keys())

                # FAST O(chunk_size) PATH FOR `measure` & `code`:
                # NEVER scans 150,000 existing model_code groups! Runs in <2ms/chunk!
                if arch in ("measure", "code"):
                    norm_buckets: dict[str, list[str]] = defaultdict(list)
                    for u in uniq:
                        nk = normalize_alias_key(u, strip_punctuation=(arch == "code"))
                        norm_buckets[nk].append(u)
                    canon_to_members: dict[str, list[str]] = {}
                    for _nk, ms in sorted(norm_buckets.items()):
                        canon = _elect_canonical_name(sorted(ms), freqs, prefer_cjk=False)
                        canon_to_members[canon] = sorted(ms)

                    batch_res = await asyncio.to_thread(
                        store.resolve_or_create_deterministic_groups_batch,
                        profile_id=profile_id,
                        attr_code=code,
                        scope_key=sk,
                        canonical_to_members=canon_to_members,
                        alias_source="v3_canonicalizer",
                    )
                    new_groups_created += batch_res["newGroups"]
                    new_aliases_created += batch_res["newAliases"]
                    dict_hit_count += batch_res["dictHits"]

                    for canon, members in canon_to_members.items():
                        for m in members:
                            mnk = normalize_alias_key(m)
                            gobj = batch_res["normToGroup"].get(mnk) or batch_res["normToGroup"].get(normalize_alias_key(canon))
                            aid = batch_res["normToAliasId"].get(mnk) or batch_res["normToAliasId"].get(normalize_alias_key(canon))
                            if gobj:
                                canonical_lookup[(code, sk, m)] = {
                                    "groupId": gobj["id"],
                                    "groupCode": gobj["groupCode"],
                                    "canonicalName": gobj["canonicalName"],
                                }
                            if aid:
                                alias_id_lookup[(code, sk, m)] = aid

                    attr_trace["scopes"][sk] = {
                        "deterministicFastPath": True,
                        "uniqueCount": len(uniq),
                        "newGroups": batch_res["newGroups"],
                        "dictHits": batch_res["dictHits"],
                    }
                    continue

                # Active-only load (excludes merged tombstones!) for `taxonomic`, `composite`, `entity`
                existing = await asyncio.to_thread(
                    store.list_groups,
                    profile_id=profile_id,
                    attr_code=code,
                    scope_key=sk,
                    exclude_merged=True,
                    include_aliases=True,
                )
                existing_alias_to_gid: dict[str, str] = {}
                existing_groups_by_id: dict[str, dict[str, Any]] = {}
                all_existing_aliases: list[str] = []
                for g in existing:
                    gid = str(g["id"])
                    existing_groups_by_id[gid] = g
                    all_existing_aliases.append(g["canonicalName"])
                    existing_alias_to_gid[normalize_alias_key(g["canonicalName"], strip_punctuation=True)] = gid
                    for al in (g.get("aliases") or []):
                        ra = str(al.get("rawAlias") or "").strip()
                        if ra:
                            all_existing_aliases.append(ra)
                            existing_alias_to_gid[normalize_alias_key(ra, strip_punctuation=True)] = gid
                            alias_id_lookup[(code, sk, ra)] = str(al["id"])

                novel_vals = [u for u in uniq if normalize_alias_key(u, strip_punctuation=True) not in existing_alias_to_gid]
                hit_vals = [u for u in uniq if normalize_alias_key(u, strip_punctuation=True) in existing_alias_to_gid]
                for hv in hit_vals:
                    dict_hit_count += freqs[hv]

                if not novel_vals:
                    for hv in hit_vals:
                        gid = existing_alias_to_gid[normalize_alias_key(hv, strip_punctuation=True)]
                        g = existing_groups_by_id[gid]
                        canonical_lookup[(code, sk, hv)] = {
                            "groupId": gid,
                            "groupCode": g.get("groupCode") or "",
                            "canonicalName": g["canonicalName"],
                        }
                        if (code, sk, hv) not in alias_id_lookup:
                            try:
                                al_row = await asyncio.to_thread(
                                    store.ensure_alias_row,
                                    profile_id=profile_id,
                                    attr_code=code,
                                    group_id=gid,
                                    raw_alias=hv,
                                    scope_key=sk,
                                    source="v3_dict_hit",
                                )
                                alias_id_lookup[(code, sk, hv)] = str(al_row["id"])
                            except Exception:
                                pass
                    attr_trace["scopes"][sk] = {"dictHitAll": True, "uniqueCount": len(uniq), "novelCount": 0}
                    continue

                # Combine historical ledger counts + current batch freqs for arrival-order-invariant canonical naming!
                hist_counts = await asyncio.to_thread(
                    store.list_alias_observation_counts,
                    profile_id=profile_id,
                    attr_code=code,
                    scope_key=sk,
                )
                combined_freqs = Counter(hist_counts)
                combined_freqs.update(freqs)
                solve_pool = sorted(set(uniq) | set(all_existing_aliases))
                subtype_canon_edges: list[tuple[str, str]] | None = None

                if arch == "entity":
                    clusters, strace, calls = await _canonicalize_entity_scope(
                        store=store,
                        profile_id=profile_id,
                        model_client=model_client,
                        sem=sem_primary,
                        attr=adef,
                        scope_key=sk,
                        scope_label=scope_labels.get(sk, ""),
                        unique_values=solve_pool,
                        freqs=combined_freqs,
                        bilingual_pairs=scoped_bilingual[sk],
                        model_code_pivots=scoped_model_pivots[sk],
                    )
                    local_calls += calls
                else:
                    clusters, subtype_canon_edges, strace, calls = await _canonicalize_concept_or_composite_attr(
                        store=store,
                        profile_id=profile_id,
                        scope_key=sk,
                        model_client=model_client,
                        sem_primary=sem_primary,
                        sem_secondary=sem_secondary,
                        attr=adef,
                        unique_values=solve_pool,
                        freqs=combined_freqs,
                        extracted_components=scoped_components[sk],
                        use_secondary_critic=use_secondary,
                    )
                    local_calls += calls

                attr_trace["scopes"][sk] = strace
                # Single-transaction delta materializer (skips untouched aliases, protects manual canonical names!)
                rec_res = await asyncio.to_thread(
                    store.reconcile_clusters_batch,
                    profile_id=profile_id,
                    attr_code=code,
                    scope_key=sk,
                    clusters=clusters,
                    subtype_canon_edges=subtype_canon_edges,
                    alias_source="v3_canonicalizer",
                )
                new_groups_created += rec_res["newGroups"]
                new_aliases_created += rec_res["newAliases"]
                merged_groups_count += rec_res["mergedGroups"]

                for cl in clusters:
                    for m in cl["members"]:
                        mnk = normalize_alias_key(m)
                        gobj = rec_res["normToGroup"].get(mnk)
                        aid = rec_res["normToAliasId"].get(mnk)
                        if gobj:
                            canonical_lookup[(code, sk, m)] = {
                                "groupId": gobj["id"],
                                "groupCode": gobj["groupCode"],
                                "canonicalName": gobj["canonicalName"],
                            }
                        if aid:
                            alias_id_lookup[(code, sk, m)] = aid

            return code, attr_trace, local_calls

        # Wave 1: all unscoped attributes in parallel!
        wave1 = await asyncio.gather(*[_solve_attribute(c) for c in unscoped_codes])
        for c, tr, calls in wave1:
            canon_traces[c] = tr
            canon_llm_calls += calls

        # Wave 2: all parent-scoped attributes (e.g. `series` keyed by immutable parent `groupCode`!) in parallel!
        wave2 = await asyncio.gather(*[_solve_attribute(c) for c in scoped_codes])
        for c, tr, calls in wave2:
            canon_traces[c] = tr
            canon_llm_calls += calls

        t_after_canon = time.perf_counter()
        cpu_after_canon = time.process_time()

        # ------------------------------------------------------------------
        # PHASE 4: Assemble Final Canonicalized Item Outputs & Ledger Commit
        # ------------------------------------------------------------------
        results: list[dict[str, Any]] = []
        total_extract_calls = 0
        failed_items = 0
        ledger_item_keys: list[str] = []
        ledger_observations: list[dict[str, Any]] = []

        for evr in evrs:
            total_extract_calls += evr["llmCalls"]
            item_error = evr.get("itemError")

            chash = compute_content_hash(
                profile_id=profile_id,
                profile_version=profile_version,
                text=evr["text"],
                images=evr["images"],
                item=evr.get("rawItem"),
            )
            stable_item_key = (
                f"{evr.get('sourceDataset') or ''}:{evr.get('recordId')}"
                if evr.get("recordId")
                else f"hash:{chash}"
            )

            if item_error:
                failed_items += 1
                full_trace = {
                    "engine": "v3_two_phase",
                    "matchedNodePath": evr["matchedNodePath"],
                    "routeTraces": evr["routeTraces"],
                    "extractTraces": evr["extractTraces"],
                    "step2Image": evr["visualTrace"],
                    "llmCalls": evr["llmCalls"],
                    "extractElapsedSec": evr["extractElapsedSec"],
                    "error": item_error,
                }
                item_id = None
                if persist_result:
                    saved = await asyncio.to_thread(
                        store.save_item,
                        profile_id=profile_id,
                        profile_version=profile_version,
                        input_text=evr["text"],
                        input_images=evr["images"],
                        attributes={},
                        groups={},
                        discovered_attributes=[],
                        matched_node_path=evr["matchedNodePath"],
                        trace=full_trace,
                        content_hash=chash,
                        image_triggered=bool((evr["visualTrace"] or {}).get("triggered")),
                        source_dataset=evr.get("sourceDataset"),
                        source_record_id=str(evr.get("recordId") or "") or None,
                        status="failed",
                        error_message=item_error,
                    )
                    item_id = saved["id"]
                results.append({
                    "index": evr["index"],
                    "itemId": item_id,
                    "recordId": evr.get("recordId"),
                    "sourceDataset": evr.get("sourceDataset"),
                    "profileId": profile_id,
                    "profileVersion": profile_version,
                    "status": "failed",
                    "errorMessage": item_error,
                    "matchedNodePath": evr["matchedNodePath"],
                    "attributes": {},
                    "groups": {},
                    "trace": full_trace,
                })
                continue

            attributes_out: dict[str, Any] = {}
            groups_out: dict[str, Any] = {}
            ledger_item_keys.append(stable_item_key)

            for code in sorted(evr["extracted"].keys()):
                slot = evr["extracted"][code]
                adef = all_attr_defs.get(code) or {}
                scope_attrs = [str(s) for s in (adef.get("scopeAttrCodes") or []) if str(s)]
                scope_key, _scope_lbl = _compute_item_scope(evr, scope_attrs)

                if slot.get("status") != "ok":
                    st_out = "explicit_other" if slot.get("status") == "explicit_other" else "missing"
                    attributes_out[code] = {
                        "status": st_out,
                        "value": None,
                        "span": slot.get("span") or "",
                        "source": slot.get("source") or "none",
                    }
                    continue

                if adef.get("multiValue"):
                    vals = slot.get("values") or []
                    g_items: list[dict[str, Any]] = []
                    canon_vals: list[str] = []
                    for v in vals:
                        g = canonical_lookup.get((code, scope_key, v))
                        if g:
                            g_items.append({**g, "rawValue": v, "path": "v3_batch_canonicalized"})
                            if g["canonicalName"] not in canon_vals:
                                canon_vals.append(g["canonicalName"])
                        aid = alias_id_lookup.get((code, scope_key, v))
                        if aid:
                            ledger_observations.append({
                                "itemKey": stable_item_key,
                                "attrCode": code,
                                "scopeKey": scope_key,
                                "aliasId": aid,
                                "source": slot.get("source") or "text",
                            })
                    attributes_out[code] = {
                        "status": "ok",
                        "value": canon_vals,
                        "rawValues": vals,
                        "span": slot.get("span") or "",
                        "source": slot.get("source") or "text",
                    }
                    groups_out[code] = {"multiValue": True, "items": g_items}
                else:
                    raw_v = _nfkc_clean(slot.get("value"))
                    g = canonical_lookup.get((code, scope_key, raw_v))
                    attributes_out[code] = {
                        "status": "ok",
                        "value": g["canonicalName"] if g else raw_v,
                        "rawValue": raw_v,
                        "span": slot.get("span") or "",
                        "dropped": slot.get("dropped") or "",
                        "source": slot.get("source") or "text",
                    }
                    if slot.get("parsedValue") is not None:
                        attributes_out[code]["parsedValue"] = slot["parsedValue"]
                    if g:
                        groups_out[code] = {
                            **g,
                            "scopeKey": scope_key,
                            "path": "v3_batch_canonicalized",
                            "rawValue": raw_v,
                        }
                    aid = alias_id_lookup.get((code, scope_key, raw_v))
                    if aid:
                        ledger_observations.append({
                            "itemKey": stable_item_key,
                            "attrCode": code,
                            "scopeKey": scope_key,
                            "aliasId": aid,
                            "source": slot.get("source") or "text",
                        })

            full_trace = {
                "engine": "v3_two_phase",
                "matchedNodePath": evr["matchedNodePath"],
                "routeTraces": evr["routeTraces"],
                "extractTraces": evr["extractTraces"],
                "step2Image": evr["visualTrace"],
                "llmCalls": evr["llmCalls"],
                "extractElapsedSec": evr["extractElapsedSec"],
            }

            item_id = None
            if persist_result:
                saved = await asyncio.to_thread(
                    store.save_item,
                    profile_id=profile_id,
                    profile_version=profile_version,
                    input_text=evr["text"],
                    input_images=evr["images"],
                    attributes=attributes_out,
                    groups=groups_out,
                    discovered_attributes=[],
                    matched_node_path=evr["matchedNodePath"],
                    trace=full_trace,
                    content_hash=chash,
                    image_triggered=bool((evr["visualTrace"] or {}).get("triggered")),
                    source_dataset=evr.get("sourceDataset"),
                    source_record_id=str(evr.get("recordId") or "") or None,
                    status="completed",
                )
                item_id = saved["id"]

            results.append({
                "index": evr["index"],
                "itemId": item_id,
                "recordId": evr.get("recordId"),
                "sourceDataset": evr.get("sourceDataset"),
                "profileId": profile_id,
                "profileVersion": profile_version,
                "status": "completed",
                "matchedNodePath": evr["matchedNodePath"],
                "attributes": attributes_out,
                "groups": groups_out,
                "trace": full_trace,
            })

        # Atomically commit observation ledger -> exact COUNT(DISTINCT item_key) hit counts!
        t_ledger_start = time.perf_counter()
        if persist_result and ledger_item_keys:
            await asyncio.to_thread(
                store.record_item_observations,
                profile_id=profile_id,
                item_keys_to_replace=ledger_item_keys,
                observations=ledger_observations,
            )
        t_ledger_end = time.perf_counter()
        t_end = t_ledger_end
        cpu_end = time.process_time()

        total_elapsed = round(t_end - t_start, 2)
        batch_out: dict[str, Any] = {
            "engine": "v3_two_phase",
            "profileId": profile_id,
            "profileVersion": profile_version,
            "totalItems": len(records),
            "succeededItems": len(records) - failed_items,
            "failedItems": failed_items,
            "extractElapsedSec": round(t_after_extract - t_start, 2),
            "canonicalizeElapsedSec": round(t_after_canon - t_after_extract, 2),
            "totalElapsedSec": total_elapsed,
            "avgSecPerItem": round(total_elapsed / max(1, len(records)), 3),
            "extractLlmCalls": total_extract_calls,
            "canonicalizeLlmCalls": canon_llm_calls,
            "totalLlmCalls": total_extract_calls + canon_llm_calls,
            "dictHitCount": dict_hit_count,
            "newGroupsCreated": new_groups_created,
            "newAliasesCreated": new_aliases_created,
            "mergedGroupsCount": merged_groups_count,
            "canonicalizationTrace": canon_traces,
            "results": results,
        }
        if emit_timing_ms:
            batch_out["timingMs"] = {
                "extractWallMs": round((t_after_extract - t_start) * 1000.0, 3),
                "extractCpuMs": round((cpu_after_extract - cpu_start) * 1000.0, 3),
                "canonicalizeWallMs": round((t_after_canon - t_phase3_start) * 1000.0, 3),
                "canonicalizeCpuMs": round((cpu_after_canon - cpu_phase3_start) * 1000.0, 3),
                "phase4WallMs": round((t_end - t_after_canon) * 1000.0, 3),
                "phase4CpuMs": round((cpu_end - cpu_after_canon) * 1000.0, 3),
                "ledgerCommitWallMs": round((t_ledger_end - t_ledger_start) * 1000.0, 3),
                "groupingAndLedgerWallMs": round((t_end - t_phase3_start) * 1000.0, 3),
                "groupingAndLedgerCpuMs": round((cpu_end - cpu_phase3_start) * 1000.0, 3),
                "totalWallMs": round((t_end - t_start) * 1000.0, 3),
                "totalCpuMs": round((cpu_end - cpu_start) * 1000.0, 3),
            }
        return batch_out

    if profile_lock is not None:
        async with profile_lock:
            return await _run_phase3_and_4()
    return await _run_phase3_and_4()
