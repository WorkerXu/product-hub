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
import re
import time
from typing import Any
import unicodedata

import httpx

from product_intel.image_prep import (
    apply_gray_world_white_balance,
    compute_sharpness_score,
    crop_normalized_bbox,
    decode_rgb_image,
    encode_pil_image,
    load_image_bytes,
)
from product_intel.model_client import ModelClient, ModelClientError
from product_intel.parsers import normalize_alias_key, parse_attribute_value
from product_intel.store import ProductIntelStore

logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")
_CODE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{1,48}$")
_MULTI_SEP_RE = re.compile(r"[\s,，、;；/|]+")
_BILINGUAL_SPLIT_RE = re.compile(r"\s*[/|｜()（）【】\[\]]+\s*")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")

# Universal non-domain unknown sentinel tokens
_UNKNOWN_TOKENS = frozenset({
    "", "null", "none", "n/a", "na", "unknown", "uncertain", "occluded",
    "unreadable", "other", "未知", "不确定", "无法判断", "看不清", "遮挡", "无", "暂无", "其他", "其它",
})


def _nfkc_clean(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(val))).strip()


def _is_unknown_sentinel(val: Any) -> bool:
    s = _nfkc_clean(val).casefold()
    return s in _UNKNOWN_TOKENS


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
    changed = True
    while changed:
        changed = False
        for sfx in sorted([str(x).strip() for x in suffixes if str(x).strip()], key=len, reverse=True):
            if len(s) > len(sfx) and s.casefold().endswith(sfx.casefold()):
                cand = s[: -len(sfx)].strip(" -_·/()（）" + _QUOTE_CHARS)
                if cand:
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
        "1. Distinguish the PRIMARY complete item offered for sale (`whole_product`) from standalone replacement parts, "
        "accessories, empty packaging, or tools (`part_or_accessory`), and from unrelated categories (`other`).\n"
        "   IMPORTANT: Parenthetical variant/component notes describing an included component on a complete product listing "
        "(especially when complete product specification fields are present) do NOT make the item `part_or_accessory`; classify it as `whole_product`.\n"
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
        d1 = p1 if isinstance(p1, dict) else {"saleObject": "", "relation": "other", "matchedAnchor": None, "anchorObj": None, "confidence": "low", "error": str(p1)}
        d2 = p2 if isinstance(p2, dict) else None
    else:
        d1 = await _call_tier("primary")
        d2 = None

    # Compare BOTH matchedAnchor AND relation across heterogeneous models
    disagree = d2 is not None and (
        d1["matchedAnchor"] != d2["matchedAnchor"]
        or d1["relation"] != d2["relation"]
    )
    # Escalate to visual check whenever:
    # - models disagree on anchor or relation, OR confidence != high
    # - classified as part_or_accessory (always confirm visually whether photo shows whole product vs loose part!)
    # - text rejected anchor despite strong CPU structured evidence (category field match or >=2 child spec fields populated!)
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
            spec_note = (
                f"\nStructured record note: {max_child_spec_hits} child-branch specification fields are populated in this record."
                if max_child_spec_hits >= 2
                else ""
            )
            async with sem_primary:
                llm_calls += 1
                vres = await model_client.chat_completion(
                    static_system_prompt=sys_prompt
                    + "\nInspect BOTH the listing text and the product image. Verify whether the PRIMARY product sold is a complete item matching a route anchor (not a loose part/accessory or unrelated item). If the image clearly shows a complete product AND full product specs are present, classify as `whole_product`.",
                    user_content=[
                        {"type": "image_url", "image_url": {"url": prep.dataUrl}},
                        {"type": "text", "text": user_msg + spec_note},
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
        "3. Modifier Sink: Put colors, marketing adjectives, shape/coating modifiers, and part nouns into `dropped` whenever `drop_modifiers` says so — NEVER let them pollute `value`.\n"
        "4. Composite Preservation: For `composite` slots, if TWO or more peer base substances are combined (e.g. dual-material / two-tone composite), list ALL base substances in `components` and preserve the composite meaning in `value` (never collapse a two-material composite into only one substance).\n"
        "5. Semantic Hygiene: If an attribute is NOT mentioned, or a raw source field contains a placeholder (`其他`/`暂无`) or an obviously wrong-domain value (e.g. a color word inside a geometric shape field), set `span`=\"\", `dropped`=\"\", `value`=null (or `values`=[]).\n"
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

        if not raw_val or _is_unknown_sentinel(raw_val):
            audited[code] = {"status": "missing", "value": None, "values": [], "span": span, "dropped": dropped, "components": [], "source": "none"}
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
            except Exception as exc:
                logger.debug("Shadow recall verification skipped due to error: %s", exc)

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

    if status != "ok" or not raw_val or _is_unknown_sentinel(raw_val):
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
    use_secondary: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], int]:
    """ROI-grounded 3-way visual supplementation with white-balance flip abstention."""
    missing_vis_attrs = [
        a for a in attrs
        if str(a.get("imagePolicy") or "never") in ("on_missing", "on_ambiguous", "always")
        and (
            str(a.get("imagePolicy")) == "always"
            or extracted.get(a["code"], {}).get("status") != "ok"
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

        # Heterogeneous secondary VLM veto check:
        # 1. If secondary returned status=ok with a contradicting class -> ABSTAIN.
        # 2. If secondary returned status=uncertain/occluded YET populated a conflicting non-sentinel observation
        #    (e.g. primary says non-metal while secondary leans two-tone/metallic!) -> ABSTAIN.
        if has_sec and isinstance(v3_raw, dict) and "error" not in v3_raw:
            ok3, val3, obs3, _reason3 = _enforce_visual_observation_consistency(v3_raw, attr)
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
                # Check whether secondary's structured observations contradict primary's observations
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
                if obs_conflict:
                    return code, None, {
                        "region": rkey,
                        "cropMeta": crop_entry.get("cropMeta"),
                        "wbMeta": crop_entry.get("wbMeta") if has_wb else None,
                        "view1": v1_raw,
                        "view2": v2_raw,
                        "view3": v3_raw,
                        "observations": obs1,
                        "decision": "abstain",
                        "reason": f"heterogeneous_uncertain_obs_conflict:{obs_conflict}",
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
) -> str:
    """100% deterministic canonical display-name election (order-invariant!)."""
    scored: list[tuple[tuple[Any, ...], str]] = []
    for u in cluster:
        fr = (frames or {}).get(u) or {}
        dropped_cnt = len(fr.get("droppedModifiers") or [])
        is_cjk = 1 if (prefer_cjk and _has_cjk(u) and not _has_latin(u)) else (0 if prefer_cjk else 1)
        has_any_cjk = 1 if (prefer_cjk and _has_cjk(u)) else 0
        # Prefer clean pure-CJK attested form without modifiers, higher corpus freq, shorter, UTF-8 tie-break
        key = (
            is_cjk,
            has_any_cjk,
            1 if dropped_cnt == 0 else 0,
            freqs.get(u, 0),
            -len(u),
            # Reverse UTF-8 so lexicographically smaller wins max()
        )
        scored.append((key, u))
    # Sort descending on numeric tuple, ascending on UTF-8 string for deterministic tie-break
    scored.sort(key=lambda item: (tuple(-x for x in item[0]), item[1]))
    return scored[0][1]


async def _canonicalize_concept_or_composite_attr(
    *,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore,
    sem_secondary: asyncio.Semaphore,
    attr: dict[str, Any],
    unique_values: list[str],
    freqs: Counter[str],
    extracted_components: dict[str, set[tuple[str, ...]]],
    use_secondary_critic: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
    """Order-invariant canonicalization for `taxonomic` and `composite` attributes."""
    if not unique_values:
        return [], {"uniqueCount": 0, "clusters": []}, 0

    arch = resolve_archetype(attr)
    gcfg = attr.get("groupingConfig") or {}
    label = attr.get("label") or attr["code"]
    target_facet = _nfkc_clean(gcfg.get("targetFacet") or attr.get("description") or label)
    exclude_facets = [str(x) for x in (gcfg.get("excludeFacets") or []) if str(x)]
    two_tone_composite = bool(gcfg.get("coordinateCompositeConcept", arch == "composite"))
    llm_calls = 0

    # Fast exact-normalization deduplication (UTF-8 sorted)
    norm_groups: dict[str, list[str]] = defaultdict(list)
    for u in sorted(unique_values):
        nk = normalize_alias_key(u, strip_punctuation=True)
        norm_groups[nk].append(u)
    reps = sorted([vs[0] for vs in norm_groups.values()])

    if len(reps) == 1:
        members = sorted(unique_values)
        canon = _elect_canonical_name(members, freqs)
        return [{"canonicalName": canon, "members": members}], {"uniqueCount": len(members), "clusters": [[canon, members]]}, 0

    # Step 3.2.1: Dual-View Context-Free Facet Decomposition (CN view + EN reversed view)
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
                },
                "required": ["arity", "droppedModifiers", "corePivots", "canonicalCn"],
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

    excl_str = ", ".join(exclude_facets) if exclude_facets else "none"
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
        f"你是电商属性语义拆解器，负责把属性「{label}」的一个取值拆解为标准语义框架。\n"
        f"核心目标维度：{target_facet}\n"
        f"需要严格剔除进 droppedModifiers 的非核心修饰维度：{excl_str}\n"
        f"{comp_rule_cn}\n"
        "规则：\n"
        "1. 必须先剔除上述全部非核心修饰词（如深浅修饰、纯度/牌号、镀层、镶嵌等），再用最简洁通用的小写英文下划线标准词输出 `corePivots`（如 cotton, aluminum, blue, round）。同一核心概念的行业同义叫法必须映射到相同标准英文词。\n"
        "2. 严禁混淆上位泛称与具体子类：如果原文未指明具体细分色系/合金种类（例如只写了泛称金属/材质而未说明具体颜色种类），必须用带 `_unspecified` 后缀的词表示，绝不可擅自归入某个具体颜色/子类。\n"
        "3. `composite` 双材质复合值（包括简写词与带分隔符的复合写法）的 `corePivots` 必须统一列出实际组合的基础物质对，不要混入多余词。\n"
        "4. `canonicalCn` 输出去掉非核心修饰后的最简洁规范中文名。\n"
        "仅返回严格 JSON。"
    )
    prompt_en = (
        f"You are an e-commerce semantic facet decomposer for attribute `{attr['code']}` ({label}).\n"
        f"Target core dimension: {target_facet}\n"
        f"Excluded non-identity modifiers to STRIP into `droppedModifiers`: {excl_str}\n"
        f"{comp_rule_en}\n"
        "Rules:\n"
        "1. First strip ALL modifiers covered by `excludeFacets`, then output concise canonical lowercase snake_case English concept pivot(s) in `corePivots` (exact industry synonyms must map to identical pivots).\n"
        "2. NEVER erase core identity distinctions AND NEVER collapse an underspecified parent term (missing a core distinguishing attribute like color/species) into a specific subtype — tag underspecified parents with `_unspecified`.\n"
        "3. For `composite` multi-substance values (both shorthand terms and delimited combinations), list the canonical pair of base substances consistently.\n"
        "4. Put the cleanest concise Chinese canonical name (without excluded modifiers) in `canonicalCn`.\n"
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
                    max_completion_tokens_override=160,
                    response_format=schema,
                    temperature_override=0.0,
                )
                return res.parsedJson

        v_cn, v_en = await asyncio.gather(_view(prompt_cn, facet_schema_cn), _view(prompt_en, facet_schema_en), return_exceptions=True)
        d_cn = v_cn if isinstance(v_cn, dict) else {}
        d_en = v_en if isinstance(v_en, dict) else {}
        p_cn = _norm_pivots(d_cn.get("corePivots"))
        p_en = _norm_pivots(d_en.get("corePivots"))
        a_cn = str(d_cn.get("arity") or "single")
        a_en = str(d_en.get("arity") or "single")

        stable = bool(p_cn and p_cn == p_en and a_cn == a_en)
        arity_stable = a_cn == a_en
        chosen_pivots = p_cn or p_en or (normalize_alias_key(term, strip_punctuation=True),)
        return term, {
            "arity": a_cn if arity_stable else "uncertain",
            "arityStable": arity_stable,
            "corePivots": chosen_pivots,
            "altPivots": p_en,
            "identityKey": (a_cn, chosen_pivots) if stable else None,
            "stable": stable,
            "canonicalCn": _nfkc_clean(d_cn.get("canonicalCn") or d_en.get("canonicalCn") or term),
            "droppedModifiers": list(d_cn.get("droppedModifiers") or d_en.get("droppedModifiers") or []),
            "viewCn": d_cn,
            "viewEn": d_en,
        }, local_calls

    frame_results = await asyncio.gather(*[_decompose_one(r) for r in reps])
    frames: dict[str, dict[str, Any]] = {}
    for term, fr, calls in frame_results:
        llm_calls += calls
        frames[term] = fr

    # Build constrained union-find over representatives
    uf = _ConstrainedUnionFind(reps)

    # Step 3.2.2: Hard Must-Not-Link Arity Barrier (single vs multi NEVER merge!)
    if two_tone_composite:
        for i, r1 in enumerate(reps):
            a1 = frames[r1]["arity"]
            if a1 not in ("single", "multi"):
                continue
            for r2 in reps[i + 1:]:
                a2 = frames[r2]["arity"]
                if a2 in ("single", "multi") and a1 != a2:
                    uf.add_cannot_link(r1, r2)

    # Collect exact stable identity-key collision pairs (to be verified by the adversarial critic,
    # preventing silent hyponym collapses like generic parent <-> specific subtype while staying order-invariant!)
    identity_pairs: set[tuple[str, str]] = set()
    key_to_reps: dict[tuple[str, tuple[str, ...]], list[str]] = defaultdict(list)
    for r in reps:
        ik = frames[r]["identityKey"]
        if ik is not None:
            key_to_reps[ik].append(r)
    for ik in sorted(key_to_reps.keys()):
        group_reps = sorted(key_to_reps[ik])
        for i, a in enumerate(group_reps):
            for b in group_reps[i + 1:]:
                identity_pairs.add((a, b))

    # Step 3.2.3: Whole-Table Pivot Consolidation (Forward + Reverse UTF-8 order, unioned & gated by 3-vote critic)
    cluster_heads = list(reps)
    fwd_pairs: set[tuple[str, str]] = set()
    rev_pairs: set[tuple[str, str]] = set()
    if 2 <= len(cluster_heads) <= 80:
        head_labels = {
            h: f"{h} [arity={frames[h]['arity']}, pivots={','.join(frames[h]['corePivots'])}]"
            for h in cluster_heads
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
                            "items": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 2,
                            },
                        },
                    },
                    "required": ["mergeGroups"],
                    "additionalProperties": False,
                },
            },
        }
        pivot_sys = (
            f"You are an ontology consolidator for attribute `{attr['code']}` ({label}).\n"
            f"Target core concept: {target_facet}\n"
            f"Excluded modifiers (ignore these differences): {excl_str}\n"
            "Given a complete list of candidate terms, output `mergeGroups`: lists of terms that denote the EXACT SAME core value.\n"
            "STRICT RULES:\n"
            "1. Actively merge true Chinese/English synonyms, shorthand-vs-full substance names, industry-equivalent names, and modifier-stripped equivalents denoting the exact same physical substance, base color hue, mechanism, or concept (ignoring `excludeFacets`).\n"
            "2. NEVER merge a single-substance material (`arity=single`) with a multi-substance composite (`arity=multi`).\n"
            "3. NEVER merge an underspecified generic parent term (missing a core subtype/color/species) with a specific subtype, and NEVER merge distinct core materials, colors, genders, shapes, or functions.\n"
            "4. Use the EXACT term string before `[arity=...]` in `mergeGroups`. If no terms should merge, return `{\"mergeGroups\": []}`."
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
                        max_completion_tokens_override=600,
                        response_format=pivot_schema,
                        temperature_override=0.0,
                    )
                data = res.parsedJson if isinstance(res.parsedJson, dict) else {}
                pairs: set[tuple[str, str]] = set()
                valid_set = set(ordered_heads)
                for grp in (data.get("mergeGroups") or []):
                    if not isinstance(grp, list):
                        continue
                    valid_m = sorted({str(x).strip() for x in grp if str(x).strip() in valid_set})
                    for i, a in enumerate(valid_m):
                        for b in valid_m[i + 1:]:
                            pairs.add((a, b))
                return pairs
            except Exception:
                return set()

        fwd_pairs, rev_pairs = await asyncio.gather(
            _consolidate_order(cluster_heads),
            _consolidate_order(list(reversed(cluster_heads))),
        )

    # Union of order-invariant identity collisions + symmetric fwd/rev proposals;
    # EVERY candidate edge must unanimously pass the 3-vote heterogeneous adversarial critic below.
    candidate_pairs = sorted(identity_pairs | fwd_pairs | rev_pairs)

    # Step 3.2.4: Rationale-Free Bidirectional Adversarial Falsification Critic on every candidate edge!
    critic_events: list[dict[str, Any]] = []
    if candidate_pairs:
        critic_schema = {
            "type": "json_schema",
            "json_schema": {
                "name": "adversarial_falsification_critic",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "coreDistinction": {"type": "string"},
                        "noValidDistinction": {"type": "boolean"},
                    },
                    "required": ["coreDistinction", "noValidDistinction"],
                    "additionalProperties": False,
                },
            },
        }
        critic_sys = (
            f"你是属性「{label}」（{attr['code']}）的独立对抗复核专家。\n"
            f"核心判别维度：{target_facet}\n"
            f"必须忽略的非核心修饰差异（绝对不可作为不同类的理由）：{excl_str}\n"
            "任务：假设 Term A 与 Term B 属于不同核心类别，尝试找出它们在核心基础物质/本质语义上的真实区别。\n"
            "严格规则：\n"
            "1. 如果二者的唯一差异仅在于行业同义叫法、同一种核心物质的简称与全称、中英文写法、复合材质简写与全写（相同基础物质对），或仅在于上述「必须忽略的非核心修饰」（如纯度/牌号/深浅词/镀层/镶嵌/形态修饰），"
            "则不存在有效核心区别，必须设置 `noValidDistinction=true`。\n"
            "2. 严禁把未指明具体细分属性（如未写明具体颜色/合金种类/细分材质种类的泛称上位词）与具体细分子类合并，也绝不可合并不同基础物质或单材质与双材质复合；此类情况必须设置 `noValidDistinction=false`。"
        )

        async def _verify_pair_adversarial(a: str, b: str) -> tuple[str, str, bool, dict[str, Any]]:
            nonlocal llm_calls
            if not uf.can_merge(a, b):
                return a, b, False, {"blocked": "cannot_link"}

            async def _ask(x: str, y: str, tier: str) -> Any:
                nonlocal llm_calls
                t_sem = sem_secondary if tier == "secondary" else sem_primary
                async with t_sem:
                    llm_calls += 1
                    res = await model_client.chat_completion(
                        static_system_prompt=critic_sys,
                        user_content=f"Term A: {x}\nTerm B: {y}",
                        tier="advanced" if tier == "secondary" else "default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=140,
                        response_format=critic_schema,
                        temperature_override=0.0,
                    )
                    return res.parsedJson

            tasks = [_ask(a, b, "primary"), _ask(b, a, "primary")]
            has_sec = bool(use_secondary_critic and model_client.has_secondary_model())
            if has_sec:
                tasks.append(_ask(a, b, "secondary"))
            outs = await asyncio.gather(*tasks, return_exceptions=True)
            d_ab = outs[0] if isinstance(outs[0], dict) else {}
            d_ba = outs[1] if isinstance(outs[1], dict) else {}
            d_sec = outs[2] if (has_sec and isinstance(outs[2], dict)) else None
            ok_primary = bool(d_ab.get("noValidDistinction") is True and d_ba.get("noValidDistinction") is True)
            ok_sec = True if (d_sec is None or "noValidDistinction" not in d_sec) else bool(d_sec.get("noValidDistinction") is True)
            ok = ok_primary and ok_sec
            return a, b, ok, {"ab": d_ab, "ba": d_ba, "secondary": d_sec}

        verdicts = await asyncio.gather(*[_verify_pair_adversarial(a, b) for a, b in candidate_pairs])
        for a, b, ok, detail in verdicts:
            critic_events.append({"a": a, "b": b, "accepted": ok, "detail": detail})
            if ok:
                uf.try_merge(a, b)

    # Expand exact-norm groups back into full clusters and elect deterministic canonical names
    final_clusters: list[dict[str, Any]] = []
    for rep_cluster in uf.clusters():
        all_members: list[str] = []
        expanded_frames: dict[str, dict[str, Any]] = {}
        for r in rep_cluster:
            nk = normalize_alias_key(r, strip_punctuation=True)
            for m in norm_groups[nk]:
                all_members.append(m)
                expanded_frames[m] = frames[r]
        all_members = sorted(set(all_members))
        canon = _elect_canonical_name(all_members, freqs, expanded_frames, prefer_cjk=True)
        final_clusters.append({"canonicalName": canon, "members": all_members})

    final_clusters.sort(key=lambda c: c["canonicalName"])
    trace = {
        "uniqueCount": len(unique_values),
        "repCount": len(reps),
        "criticEvents": critic_events,
        "clusters": [[c["canonicalName"], c["members"]] for c in final_clusters],
    }
    return final_clusters, trace, llm_calls


async def _canonicalize_entity_scope(
    *,
    model_client: ModelClient,
    sem: asyncio.Semaphore,
    attr: dict[str, Any],
    scope_label: str,
    unique_values: list[str],
    freqs: Counter[str],
    bilingual_pairs: list[tuple[str, str]],
    model_code_pivots: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
    """Anti-confabulation entity canonicalizer: Corpus Pivots + Bidirectional Contrastive Slate + Knowledge Critic."""
    if not unique_values:
        return [], {"uniqueCount": 0, "clusters": []}, 0

    gcfg = attr.get("groupingConfig") or {}
    strip_sfx = [str(x) for x in (gcfg.get("stripSuffixes") or []) if str(x)]
    is_scoped = bool(scope_label)
    llm_calls = 0

    # Step 3.3.1: Same-script deterministic normalization (case-fold + suffix strip)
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

    # Step 3.3.3: Corpus Ground-Truth Evidence — Cross-item model_code prefix pivots
    # Build prefix sets per representative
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

    # Step 3.3.4: Parent-Scoped Bidirectional Contrastive Slate Matching (Latin <-> CJK)
    # Collect remaining unmerged single-script clusters (Latin set L vs CJK set C)
    latin_reps: list[str] = []
    cjk_reps: list[str] = []
    for cl in uf.clusters():
        has_l = any(_script_kind(x) == "latin" for x in cl)
        has_c = any(_script_kind(x) == "cjk" for x in cl)
        if has_l and not has_c:
            latin_reps.append(cl[0])
        elif has_c and not has_l:
            cjk_reps.append(cl[0])

    slate_events: list[dict[str, Any]] = []
    if latin_reps and cjk_reps:
        scope_desc = f" under parent `{scope_label}`" if scope_label else ""
        label = attr.get("label") or attr["code"]

        async def _run_slate(src_list: list[str], tgt_list: list[str], direction: str) -> dict[str, str | None]:
            nonlocal llm_calls
            props = {
                s: {"anyOf": [{"type": "string", "enum": tgt_list}, {"type": "null"}]}
                for s in src_list
            }
            schema = {
                "type": "json_schema",
                "json_schema": {
                    "name": f"contrastive_slate_{direction}",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": props,
                        "required": src_list,
                        "additionalProperties": False,
                    },
                },
            }
            sys_prompt = (
                f"You are an official bilingual entity alignment table solver for `{attr['code']}` ({label}){scope_desc}.\n"
                "You are given the complete set of Source names and Target names. Perform strict 1-to-1 official translation alignment.\n"
                "CRITICAL ANTI-CONFABULATION RULES:\n"
                "1. Map a source name to a target name ONLY IF they are 100% certain official bilingual equivalents of the EXACT SAME entity.\n"
                "2. NEVER match two different sibling lines/models just because they belong to the same brand!\n"
                "3. If the true counterpart is NOT in the Target list, output `null`. Never force a match.\n"
                "Return strict JSON mapping every Source name to its exact Target match or null."
            )
            user_msg = (
                "Source names:\n" + "\n".join(f"- {s}" for s in src_list)
                + "\n\nTarget names:\n" + "\n".join(f"- {t}" for t in tgt_list)
            )
            try:
                async with sem:
                    llm_calls += 1
                    res = await model_client.chat_completion(
                        static_system_prompt=sys_prompt,
                        user_content=user_msg,
                        tier="default",
                        thinking=False,
                        expect_json=True,
                        max_completion_tokens_override=400,
                        response_format=schema,
                        temperature_override=0.0,
                    )
                raw = res.parsedJson if isinstance(res.parsedJson, dict) else {}
                tgt_set = set(tgt_list)
                return {s: (raw.get(s) if raw.get(s) in tgt_set else None) for s in src_list}
            except Exception:
                return {s: None for s in src_list}

        fwd_map, bwd_map = await asyncio.gather(
            _run_slate(latin_reps, cjk_reps, "l2c"),
            _run_slate(cjk_reps, latin_reps, "c2l"),
        )

        # Find strict 1-to-1 bidirectional cycles (l -> c AND c -> l)
        cycle_pairs = [
            (l, c)
            for l, c in sorted(fwd_map.items())
            if c is not None and bwd_map.get(c) == l
        ]

        # Independent Knowledge Critic (withholds the slate pairing to verify zero confabulation!)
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
                    },
                    "required": ["officialChinese", "officialEnglish"],
                    "additionalProperties": False,
                },
            },
        }
        know_sys = (
            f"You are an independent encyclopedia reference for `{attr['code']}` ({label}){scope_desc}.\n"
            "Given ONE entity name, state its exact official Chinese name and exact official English/Latin name if widely known; "
            "if uncertain, return null. Return strict JSON only."
        )

        async def _verify_cycle_independent(l: str, c: str) -> tuple[str, str, bool, dict[str, Any]]:
            nonlocal llm_calls
            # Check model_code disjointness veto (if both have multi-item disjoint model families, block!)
            pl, pc = rep_prefixes.get(l) or set(), rep_prefixes.get(c) or set()
            if len(pl) >= 2 and len(pc) >= 2 and not (pl & pc):
                return l, c, False, {"blocked": "disjoint_model_code_families", "pl": sorted(pl), "pc": sorted(pc)}

            async def _recall(name: str) -> Any:
                nonlocal llm_calls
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
                    return res.parsedJson

            r_l, r_c = await asyncio.gather(_recall(l), _recall(c), return_exceptions=True)
            d_l = r_l if isinstance(r_l, dict) else {}
            d_c = r_c if isinstance(r_c, dict) else {}

            rec_cn_of_l = normalize_alias_key(_strip_entity_suffixes(str(d_l.get("officialChinese") or ""), strip_sfx), strip_punctuation=True)
            rec_en_of_c = normalize_alias_key(_strip_entity_suffixes(str(d_c.get("officialEnglish") or ""), strip_sfx), strip_punctuation=True)
            nk_l = normalize_alias_key(_strip_entity_suffixes(l, strip_sfx), strip_punctuation=True)
            nk_c = normalize_alias_key(_strip_entity_suffixes(c, strip_sfx), strip_punctuation=True)

            # Both independent blind recalls must land on the exact counterpart!
            cn_match = bool(rec_cn_of_l and (rec_cn_of_l == nk_c or nk_c in rec_cn_of_l or rec_cn_of_l in nk_c))
            en_match = bool(rec_en_of_c and (rec_en_of_c == nk_l or nk_l in rec_en_of_c or rec_en_of_c in nk_l))
            # For scoped series (high confabulation risk), require BOTH blind directions to match!
            ok = (cn_match and en_match) if is_scoped else (cn_match or en_match)
            return l, c, ok, {"recallLatin": d_l, "recallCjk": d_c, "cnMatch": cn_match, "enMatch": en_match}

        if cycle_pairs:
            checks = await asyncio.gather(*[_verify_cycle_independent(l, c) for l, c in cycle_pairs])
            for l, c, ok, detail in checks:
                slate_events.append({"latin": l, "cjk": c, "accepted": ok, "detail": detail})
                if ok:
                    uf.try_merge(l, c)

    # Also check same-script near-duplicates (e.g., CJK transliteration variants like "迈克·科尔斯" vs "迈克高仕" or "万国" vs "IWC万国表")
    cur_clusters = uf.clusters()
    if 2 <= len(cur_clusters) <= 60:
        # Substring / mixed-script containment check (deterministic, zero confabulation)
        # e.g. "IWC万国表" contains "IWC" and "万国"
        heads = [c[0] for c in cur_clusters]
        for i, h1 in enumerate(heads):
            nk1 = normalize_alias_key(_strip_entity_suffixes(h1, strip_sfx), strip_punctuation=True)
            for h2 in heads[i + 1:]:
                nk2 = normalize_alias_key(_strip_entity_suffixes(h2, strip_sfx), strip_punctuation=True)
                # Only merge when one string is an explicit mixed-script bilingual combo containing the other!
                if _script_kind(h1) == "mixed" and len(nk2) >= 2 and nk2 in nk1:
                    uf.try_merge(h1, h2)
                elif _script_kind(h2) == "mixed" and len(nk1) >= 2 and nk1 in nk2:
                    uf.try_merge(h1, h2)

    final_clusters: list[dict[str, Any]] = []
    for rep_cluster in uf.clusters():
        all_members: list[str] = []
        for r in rep_cluster:
            nk = normalize_alias_key(_strip_entity_suffixes(r, strip_sfx), strip_punctuation=True) or normalize_alias_key(r, strip_punctuation=True)
            all_members.extend(norm_groups[nk])
        all_members = sorted(set(all_members))
        canon = _elect_canonical_name(all_members, freqs, prefer_cjk=True)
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
) -> dict[str, Any]:
    """Execute full Two-Phase Concurrent, Order-Invariant Extraction & Cold-Start Canonicalization."""
    t_start = time.perf_counter()
    profile_id = profile["id"]
    profile_version = int(profile["version"])
    tree = store.get_profile_tree(profile_id)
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
        # Generic cross-category field names that should not count as branch-specific spec evidence
        generic_fields = {"title", "name", "category_name", "category", "brand_name", "brand", "series_name", "series_other_name", "model", "sku_name", "properties_text", "arguments_text"}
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
                for fk in (ca.get("sourceFieldHints") or []):
                    sf = str(fk).strip()
                    if sf and sf not in generic_fields:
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

        cur_node = root_node
        depth = 0
        while cur_node is not None and depth < 8:
            own_attrs = [a for a in (cur_node.get("attributes") or []) if a.get("enabled", True)]
            route_attr, anchors, anchor_to_child, anchor_child_spec_hints = _node_route_info(cur_node)
            non_route_attrs = [a for a in own_attrs if not route_attr or a["code"] != route_attr["code"]]

            # Extract non-route attributes of current node (1 pass)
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
                    # Non-anchor / open exit! Record saleObject as non-routed category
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
        }

    try:
        evrs = await asyncio.gather(*[_process_one_item(i, r) for i, r in enumerate(records)])
    finally:
        await http_client.aclose()

    t_after_extract = time.perf_counter()

    # ------------------------------------------------------------------
    # PHASE 3: Order-Invariant Corpus-Level Canonicalization (UTF-8 Sorted!)
    # ------------------------------------------------------------------
    # Collect all attribute definitions across all routed items
    all_attr_defs: dict[str, dict[str, Any]] = {}
    for evr in evrs:
        for code, adef in evr["activeAttrDefs"].items():
            all_attr_defs.setdefault(code, adef)

    # Topological order: unscoped attributes first (so `brand` resolves before scoped `series`!)
    attr_codes_sorted = sorted(
        all_attr_defs.keys(),
        key=lambda c: (1 if all_attr_defs[c].get("scopeAttrCodes") else 0, c),
    )

    # Map: (attrCode, scopeKey, rawValue) -> canonicalGroup dict {id, groupCode, canonicalName}
    canonical_lookup: dict[tuple[str, str, str], dict[str, Any]] = {}
    canon_traces: dict[str, Any] = {}
    canon_llm_calls = 0

    # Track operational metrics for batch jobs & audits
    dict_hit_count = 0
    new_groups_created = 0

    def _materialize_cluster(
        attr_code: str,
        scope_key: str,
        canonical_name: str,
        members: list[str],
        preset_groups_by_norm: dict[str, dict[str, Any]],
        member_freqs: Counter[str] | None = None,
    ) -> dict[str, Any]:
        nonlocal dict_hit_count, new_groups_created
        # Check if any member matches an existing active/preset group in store (preserves stable group IDs across batches!)
        matched_group: dict[str, Any] | None = None
        for cand in [canonical_name, *members]:
            nk = normalize_alias_key(cand, strip_punctuation=True)
            if nk in preset_groups_by_norm:
                matched_group = preset_groups_by_norm[nk]
                break

        created_now = False
        if matched_group is None:
            nk_canon = normalize_alias_key(canonical_name, strip_punctuation=True) or normalize_alias_key(canonical_name)
            matched_group, created_now = store.create_group_for_value_atomic(
                profile_id=profile_id,
                attr_code=attr_code,
                scope_key=scope_key,
                raw_value=canonical_name,
                normalized_alias=normalize_alias_key(canonical_name),
                canonical_name=canonical_name,
                status="active",
                alias_source="v3_canonicalizer",
            )
            preset_groups_by_norm[nk_canon] = matched_group
            if created_now:
                new_groups_created += 1

        gid = matched_group["id"]
        canon_nk = normalize_alias_key(matched_group["canonicalName"], strip_punctuation=True)
        for m in sorted(set(members)):
            if not m:
                continue
            hits = int((member_freqs or {}).get(m, 0))
            if hits <= 0:
                continue
            is_canon_alias = (m == matched_group["canonicalName"]) or (normalize_alias_key(m, strip_punctuation=True) == canon_nk)
            target_alias = matched_group["canonicalName"] if is_canon_alias else m
            # First hit already counted if we just created this group with canonical_name
            extra_hits = max(0, hits - 1) if (created_now and is_canon_alias) else hits
            if not is_canon_alias:
                # Ensure alias row exists (counts 1 hit on creation, or increments by 1 if existing)
                try:
                    store.upsert_alias_and_hit(
                        profile_id=profile_id,
                        attr_code=attr_code,
                        group_id=gid,
                        raw_alias=target_alias,
                        scope_key=scope_key,
                        source="v3_canonicalizer",
                    )
                    extra_hits = max(0, hits - 1)
                except Exception:
                    extra_hits = 0
            for _ in range(extra_hits):
                try:
                    store.upsert_alias_and_hit(
                        profile_id=profile_id,
                        attr_code=attr_code,
                        group_id=gid,
                        raw_alias=target_alias,
                        scope_key=scope_key,
                        source="v3_canonicalizer",
                    )
                except Exception:
                    break
        return {
            "groupId": gid,
            "groupCode": matched_group.get("groupCode") or "",
            "canonicalName": matched_group["canonicalName"],
        }

    # Resolve route attributes first (binding preset anchor IDs cleanly)
    route_codes = set()
    for evr in evrs:
        for rt in evr["routeTraces"]:
            route_codes.add(rt["attrCode"])

    # Gather code-level model_code prefixes for corpus pivot mining
    code_attr_codes = [c for c in attr_codes_sorted if resolve_archetype(all_attr_defs[c]) == "code"]

    # Process unscoped attributes concurrently in one wave, then scoped attributes in wave 2!
    unscoped_codes = [c for c in attr_codes_sorted if not all_attr_defs[c].get("scopeAttrCodes") and c not in route_codes]
    scoped_codes = [c for c in attr_codes_sorted if all_attr_defs[c].get("scopeAttrCodes") and c not in route_codes]

    # Route attribute group binding (strictly preserves preset anchors; non-anchors stay separate!)
    for rcode in sorted(route_codes):
        existing = store.list_groups(profile_id=profile_id, attr_code=rcode, include_aliases=True)
        preset_by_norm: dict[str, dict[str, Any]] = {}
        for g in existing:
            preset_by_norm[normalize_alias_key(g["canonicalName"], strip_punctuation=True)] = g
            for al in (g.get("aliases") or []):
                preset_by_norm[normalize_alias_key(al.get("rawAlias"), strip_punctuation=True)] = g

        for evr in evrs:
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
            else:
                # Non-anchor open exit category: create/lookup deterministic group cleanly
                nk = normalize_alias_key(val, strip_punctuation=True)
                if nk in preset_by_norm:
                    g = preset_by_norm[nk]
                    canonical_lookup[(rcode, "", val)] = {
                        "groupId": g["id"],
                        "groupCode": g.get("groupCode") or "",
                        "canonicalName": g["canonicalName"],
                    }
                else:
                    g_info = _materialize_cluster(rcode, "", val, [val], preset_by_norm, Counter({val: 1}))
                    canonical_lookup[(rcode, "", val)] = g_info

    async def _solve_attribute(code: str) -> tuple[str, dict[str, Any], int]:
        nonlocal dict_hit_count
        adef = all_attr_defs[code]
        arch = resolve_archetype(adef)
        scope_attrs = [str(s) for s in (adef.get("scopeAttrCodes") or []) if str(s)]
        local_calls = 0

        # Partition observations by resolved scope_key ("" for unscoped, canonical parent name for scoped)
        scoped_freqs: dict[str, Counter[str]] = defaultdict(Counter)
        scoped_components: dict[str, dict[str, set[tuple[str, ...]]]] = defaultdict(lambda: defaultdict(set))
        scoped_bilingual: dict[str, list[tuple[str, str]]] = defaultdict(list)
        scoped_model_pivots: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

        for evr in evrs:
            slot = evr["extracted"].get(code)
            if not slot or slot.get("status") != "ok":
                continue
            vals = slot.get("values") or ([slot["value"]] if slot.get("value") else [])
            vals = [_nfkc_clean(v) for v in vals if _nfkc_clean(v) and not _is_unknown_sentinel(v)]
            if not vals:
                continue

            # Resolve scope key from already-canonicalized parent attribute(s)
            scope_parts: list[str] = []
            for sa in scope_attrs:
                pslot = evr["extracted"].get(sa)
                if pslot and pslot.get("status") == "ok" and pslot.get("value"):
                    pval = _nfkc_clean(pslot["value"])
                    pg = canonical_lookup.get((sa, "", pval))
                    scope_parts.append(pg["canonicalName"] if pg else pval)
            scope_key = " / ".join(scope_parts)

            for v in vals:
                scoped_freqs[scope_key][v] += 1
                comps = tuple(sorted(set(slot.get("components") or [])))
                if comps:
                    scoped_components[scope_key][v].add(comps)
                # Attach EXACT full normalized identifier pivots ONLY for attributes explicitly declared in
                # `groupingConfig.pivotIdentifierAttrs` (never shared sub-component codes or short prefixes!)
                pivot_id_attrs = (adef.get("groupingConfig") or {}).get("pivotIdentifierAttrs") or []
                if arch == "entity" and pivot_id_attrs:
                    for cc in pivot_id_attrs:
                        cslot = evr["extracted"].get(str(cc))
                        if cslot and cslot.get("status") == "ok" and cslot.get("value"):
                            calnum = re.sub(r"[^A-Z0-9]", "", str(cslot["value"]).upper())
                            if len(calnum) >= 5:
                                scoped_model_pivots[scope_key][v].add(f"{cc}:{calnum}")

            # Attach intra-item bilingual witnesses mined during extraction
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
            existing = store.list_groups(profile_id=profile_id, attr_code=code, scope_key=sk, include_aliases=True)
            preset_by_norm: dict[str, dict[str, Any]] = {}
            existing_canon_names: list[str] = []
            for g in existing:
                existing_canon_names.append(g["canonicalName"])
                preset_by_norm[normalize_alias_key(g["canonicalName"], strip_punctuation=True)] = g
                for al in (g.get("aliases") or []):
                    preset_by_norm[normalize_alias_key(al.get("rawAlias"), strip_punctuation=True)] = g

            # Incremental fast path: values already present in store aliases resolve in 0 LLM calls!
            novel_vals = [u for u in uniq if normalize_alias_key(u, strip_punctuation=True) not in preset_by_norm]
            hit_vals = [u for u in uniq if normalize_alias_key(u, strip_punctuation=True) in preset_by_norm]
            for hv in hit_vals:
                g = preset_by_norm[normalize_alias_key(hv, strip_punctuation=True)]
                canonical_lookup[(code, sk, hv)] = {
                    "groupId": g["id"],
                    "groupCode": g.get("groupCode") or "",
                    "canonicalName": g["canonicalName"],
                }
                dict_hit_count += freqs[hv]
                for _ in range(freqs[hv]):
                    try:
                        store.upsert_alias_and_hit(
                            profile_id=profile_id,
                            attr_code=code,
                            group_id=g["id"],
                            raw_alias=hv,
                            scope_key=sk,
                            source="v3_dict_hit",
                            create_if_missing=False,
                        )
                    except Exception:
                        break

            if not novel_vals:
                attr_trace["scopes"][sk] = {"dictHitAll": True, "uniqueCount": len(uniq), "novelCount": 0}
                continue

            # For cross-batch & incremental parity: include existing active canonical names in Stage 3 solver
            # whenever novel unseen values arrive against a populated catalog!
            solve_pool = sorted(set(novel_vals) | set(existing_canon_names)) if existing_canon_names else novel_vals

            if arch in ("measure", "code"):
                # 100% deterministic CPU grouping (0 LLM calls!)
                norm_buckets: dict[str, list[str]] = defaultdict(list)
                for u in solve_pool:
                    nk = normalize_alias_key(u, strip_punctuation=(arch == "code"))
                    norm_buckets[nk].append(u)
                clusters = [
                    {"canonicalName": _elect_canonical_name(sorted(ms), freqs, prefer_cjk=False), "members": sorted(ms)}
                    for _, ms in sorted(norm_buckets.items())
                ]
                strace = {"deterministic": True, "uniqueCount": len(uniq), "novelCount": len(novel_vals), "clusters": [[c["canonicalName"], c["members"]] for c in clusters]}
            elif arch == "entity":
                clusters, strace, calls = await _canonicalize_entity_scope(
                    model_client=model_client,
                    sem=sem_primary,
                    attr=adef,
                    scope_label=sk,
                    unique_values=solve_pool,
                    freqs=freqs,
                    bilingual_pairs=scoped_bilingual[sk],
                    model_code_pivots=scoped_model_pivots[sk],
                )
                local_calls += calls
            else:
                clusters, strace, calls = await _canonicalize_concept_or_composite_attr(
                    model_client=model_client,
                    sem_primary=sem_primary,
                    sem_secondary=sem_secondary,
                    attr=adef,
                    unique_values=solve_pool,
                    freqs=freqs,
                    extracted_components=scoped_components[sk],
                    use_secondary_critic=use_secondary,
                )
                local_calls += calls

            attr_trace["scopes"][sk] = strace
            novel_set = set(novel_vals)
            for cl in clusters:
                # Only materialize clusters that contain at least one novel value from this batch
                if not (set(cl["members"]) & novel_set):
                    continue
                g_info = _materialize_cluster(code, sk, cl["canonicalName"], cl["members"], preset_by_norm, freqs)
                for m in cl["members"]:
                    if m in novel_set:
                        canonical_lookup[(code, sk, m)] = g_info

        return code, attr_trace, local_calls

    # Wave 1: all unscoped attributes in parallel!
    wave1 = await asyncio.gather(*[_solve_attribute(c) for c in unscoped_codes])
    for c, tr, calls in wave1:
        canon_traces[c] = tr
        canon_llm_calls += calls

    # Wave 2: all parent-scoped attributes (e.g., `series` scoped by canonical `brand`) in parallel!
    wave2 = await asyncio.gather(*[_solve_attribute(c) for c in scoped_codes])
    for c, tr, calls in wave2:
        canon_traces[c] = tr
        canon_llm_calls += calls

    t_after_canon = time.perf_counter()

    # ------------------------------------------------------------------
    # PHASE 4: Assemble Final Canonicalized Item Outputs & Persist
    # ------------------------------------------------------------------
    results: list[dict[str, Any]] = []
    total_extract_calls = 0

    for evr in evrs:
        total_extract_calls += evr["llmCalls"]
        attributes_out: dict[str, Any] = {}
        groups_out: dict[str, Any] = {}

        # Sort attribute keys deterministically
        for code in sorted(evr["extracted"].keys()):
            slot = evr["extracted"][code]
            adef = all_attr_defs.get(code) or {}
            scope_attrs = [str(s) for s in (adef.get("scopeAttrCodes") or []) if str(s)]
            scope_parts: list[str] = []
            for sa in scope_attrs:
                pslot = evr["extracted"].get(sa)
                if pslot and pslot.get("status") == "ok" and pslot.get("value"):
                    pval = _nfkc_clean(pslot["value"])
                    pg = canonical_lookup.get((sa, "", pval))
                    scope_parts.append(pg["canonicalName"] if pg else pval)
            scope_key = " / ".join(scope_parts)

            if slot.get("status") != "ok":
                attributes_out[code] = {
                    "status": "missing",
                    "value": None,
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

        full_trace = {
            "engine": "v3_two_phase",
            "matchedNodePath": evr["matchedNodePath"],
            "routeTraces": evr["routeTraces"],
            "extractTraces": evr["extractTraces"],
            "step2Image": evr["visualTrace"],
            "llmCalls": evr["llmCalls"],
            "extractElapsedSec": evr["extractElapsedSec"],
        }

        item_id: str | None = None
        if persist_result:
            chash = hashlib.sha256(
                json.dumps(
                    {"p": profile_id, "v": profile_version, "t": evr["text"], "i": evr["images"]},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()[:32]
            saved = store.save_item(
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
            "matchedNodePath": evr["matchedNodePath"],
            "attributes": attributes_out,
            "groups": groups_out,
            "trace": full_trace,
        })

    total_elapsed = round(time.perf_counter() - t_start, 2)
    return {
        "engine": "v3_two_phase",
        "profileId": profile_id,
        "profileVersion": profile_version,
        "totalItems": len(records),
        "extractElapsedSec": round(t_after_extract - t_start, 2),
        "canonicalizeElapsedSec": round(t_after_canon - t_after_extract, 2),
        "totalElapsedSec": total_elapsed,
        "avgSecPerItem": round(total_elapsed / max(1, len(records)), 3),
        "extractLlmCalls": total_extract_calls,
        "canonicalizeLlmCalls": canon_llm_calls,
        "totalLlmCalls": total_extract_calls + canon_llm_calls,
        "dictHitCount": dict_hit_count,
        "newGroupsCreated": new_groups_created,
        "canonicalizationTrace": canon_traces,
        "results": results,
    }
