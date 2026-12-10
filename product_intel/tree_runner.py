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
from product_intel.model_client import ModelClient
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
    "none",
    "null",
    "nil",
    "n/a",
    "na",
    "unknown",
    "other",
    "missing",
    "unspecified",
    "-",
    "--",
    "---",
    "/",
    "—",
}

_SENTENCE_PUNCT_RE = re.compile(r"[。！？；!?\;\n\r]")
_HYPHEN_SPACE_RE = re.compile(r"[\s\-–—]+")


def is_placeholder_value(val: Any) -> bool:
    if val is None:
        return True
    s = str(val).strip()
    if not s:
        return True
    norm = normalize_alias_key(s)
    return not norm or norm in _PLACEHOLDER_TERMS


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


def build_standard_guided_system_prompt(
    attr: dict[str, Any],
    canonical_names: list[str],
    *,
    is_tiebreaker: bool = False,
) -> str:
    """Static system prompt containing ONLY canonical standard terms (ZERO aliases)."""
    header = (
        "You are a focused e-commerce attribute tie-breaker engine. "
        "Select AT MOST ONE best matching standard term from the candidate list below, or return NONE."
        if is_tiebreaker
        else "You are a focused e-commerce single-attribute extraction and standard-term alignment engine."
    )
    lines = [
        header,
        f"Target Attribute: code={attr['code']}, label={attr['label']}, valueType={attr.get('valueType', 'text')}.",
    ]
    if attr.get("description"):
        lines.append(f"Description: {attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"Extraction Hint: {attr['extractionHint']}")
    lines.extend(
        [
            "",
            "Rules:",
            '- Return "MATCH" ONLY if the product explicitly belongs to one standard term in Standard Terms below. Copy that exact string into `matchedCanonical`, and put the concise atomic phrase from the product text into `term`.',
            '- Return "NONE" if the product explicitly mentions this attribute, but it does NOT match any term in Standard Terms. Set `matchedCanonical` to null, extract the concise atomic phrase into `term`, and provide a clean `suggestedCanonical`.',
            '- Return "MISSING" if the product does NOT mention this attribute at all. Set `matchedCanonical`, `term`, and `suggestedCanonical` to null. NEVER output placeholder words like "无", "未知", "暂无", "不详", "其他", "none", or "null".',
            "- `term` must be a concise atomic value (not a full sentence).",
            'Return STRICT JSON: {"status": "MATCH"|"NONE"|"MISSING", "matchedCanonical": string|null, "term": string|null, "suggestedCanonical": string|null, "confidence": <0.0-1.0>}',
            "",
            "Standard Terms:",
            json.dumps(canonical_names, ensure_ascii=False),
        ]
    )
    return "\n".join(lines)


def build_exact_code_system_prompt(attr: dict[str, Any]) -> str:
    lines = [
        "You are a focused e-commerce exact identifier/code extraction engine.",
        f"Target Attribute: code={attr['code']}, label={attr['label']}.",
    ]
    if attr.get("description"):
        lines.append(f"Description: {attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"Extraction Hint: {attr['extractionHint']}")
    lines.extend(
        [
            "",
            "Rules:",
            "- Extract ONLY the exact verbatim model/SKU/color/reference code from the product text. Do not invent or guess.",
            '- If the attribute is not mentioned, return {"status": "MISSING", "code": null, "evidence": "", "confidence": 0.0}.',
            'Return STRICT JSON: {"status": "OK"|"MISSING", "code": string|null, "evidence": "<exact quote>", "confidence": <0.0-1.0>}',
        ]
    )
    return "\n".join(lines)


def build_raw_only_system_prompt(attr: dict[str, Any]) -> str:
    lines = [
        "You are a focused e-commerce single-attribute value extraction engine.",
        f"Target Attribute: code={attr['code']}, label={attr['label']}, valueType={attr.get('valueType', 'text')}.",
    ]
    if attr.get("description"):
        lines.append(f"Description: {attr['description']}")
    if attr.get("extractionHint"):
        lines.append(f"Extraction Hint: {attr['extractionHint']}")
    parse_cfg = attr.get("parseConfig") or {}
    if parse_cfg:
        lines.append(f"Parse Config: {json.dumps(parse_cfg, ensure_ascii=False, sort_keys=True)}")
    lines.extend(
        [
            "",
            "Rules:",
            "- Extract ONLY the value supported by the input product text. Never fabricate missing values.",
            '- For numeric attributes, ALWAYS preserve the exact original number AND unit from text (e.g. "4.0cm", "40mm").',
            "- For composite attributes, return either the verbatim dimension phrase or an object of subField values.",
            '- If not mentioned, return {"status": "MISSING", "rawValue": null, "evidence": "", "confidence": 0.0}.',
            'Return STRICT JSON: {"status": "OK"|"MISSING"|"AMBIGUOUS", "rawValue": <string|number|object|array|null>, "evidence": "<exact quote>", "confidence": <0.0-1.0>}',
        ]
    )
    return "\n".join(lines)


def build_single_attr_image_system_prompt(attr: dict[str, Any]) -> str:
    img_cfg = attr.get("imageConfig") or {}
    lines = [
        "You are a precise multimodal e-commerce visual single-attribute extraction engine.",
        "CRITICAL ANTI-HALLUCINATION RULE: Report only text that is clearly legible and attributes clearly visible; leave unclear/unseen fields null.",
        f"Target Attribute: code={attr['code']}, label={attr['label']}, valueType={attr.get('valueType', 'text')}.",
    ]
    if attr.get("extractionHint"):
        lines.append(f"Extraction Hint: {attr['extractionHint']}")
    if img_cfg.get("visualHint"):
        lines.append(f"Visual Hint: {img_cfg['visualHint']}")
    if img_cfg.get("requiresOcr"):
        lines.append("OCR Required: Read printed/engraved codes or labels accurately.")
    lines.append(
        'Return STRICT JSON: {"rawValue": <value|null>, "imageIndex": <0-based int>, "evidence": "<visual cue or legible text>", "confidence": <0.0-1.0>, "status": "ok"|"missing"|"ambiguous"}'
    )
    return "\n".join(lines)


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

    # Image preparation cache per budget_mode ("standard" | "ocr") + summary trace
    prepared_img_cache: dict[str, tuple[list[PreparedImage], list[dict[str, Any]]]] = {}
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
    }

    async def _get_prepared_images(budget_mode: str) -> tuple[list[PreparedImage], list[dict[str, Any]]]:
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

    async def _run_single_attr_vlm(attr: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal total_llm_calls
        if not clean_images:
            step2_image_trace["reason"] = "no_images_provided"
            return None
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
            return None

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
        user_parts: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": img.dataUrl}} for img in prepared_imgs
        ]
        user_parts.append(
            {
                "type": "text",
                "text": (
                    f"Original Text Snippet:\n{clean_text[:1200] or '(empty text)'}\n\n"
                    f"Extract visual attribute `{code}` ({attr['label']})."
                ),
            }
        )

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

        obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
        # Support either flat {"rawValue": ...} or nested {"attributes": {code: {...}}}
        if isinstance(obj.get("attributes"), dict) and code in obj["attributes"]:
            obj = obj["attributes"][code] if isinstance(obj["attributes"][code], dict) else {"rawValue": obj["attributes"][code]}

        raw_val = obj.get("rawValue") if "rawValue" in obj else obj.get("value")
        if is_placeholder_value(raw_val):
            return None
        ev = str(obj.get("evidence") or "").strip()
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
        llm_status = str(obj.get("status") or "").strip().lower() or None
        if llm_status == "missing":
            return None
        if code not in step2_image_trace["filledAttrCodes"]:
            step2_image_trace["filledAttrCodes"].append(code)
        return {
            "rawValue": raw_val,
            "evidence": ev or "[图1] 视觉补抽",
            "confidence": round(max(0.0, min(1.0, conf)), 4),
            "llmStatus": llm_status,
        }

    async def _run_standard_guided_llm(
        *,
        attr: dict[str, Any],
        scope_key: str,
        user_input_text: str,
    ) -> dict[str, Any]:
        """Run chunked standard_guided 2B calls (ZERO aliases in prompt) + tie-breaker + auto-alias."""
        nonlocal total_llm_calls
        code = attr["code"]
        max_groups = max(5, min(200, int(attr.get("maxGroupsPerCall") or 40)))
        auto_alias_enabled = bool(attr.get("autoAliasEnabled", True))
        auto_alias_max_len = max(1, min(200, int(attr.get("autoAliasMaxLen") or 20)))
        new_status = _get_new_group_status(attr)
        model_tier = _get_model_tier(attr)

        # Active groups sorted deterministically by groupCode (ZERO aliases loaded or placed in prompt!)
        active_groups = store.list_groups(
            profile_id=profile_id,
            attr_code=code,
            scope_key=scope_key,
            status="active",
            include_aliases=False,
        )

        chunks: list[list[dict[str, Any]]] = (
            [active_groups[i : i + max_groups] for i in range(0, len(active_groups), max_groups)]
            if active_groups
            else [[]]
        )
        llm_calls_here = 0

        async def _call_chunk(chunk_grps: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            nonlocal total_llm_calls, llm_calls_here
            canon_names = [str(g["canonicalName"]) for g in chunk_grps]
            sys_prompt = build_standard_guided_system_prompt(attr, canon_names, is_tiebreaker=False)
            async with chunk_sem:
                total_llm_calls += 1
                llm_calls_here += 1
                res = await model_client.chat_completion(
                    static_system_prompt=sys_prompt,
                    user_content=f"Product Text:\n{user_input_text or '(empty text)'}",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=False,
                    expect_json=True,
                )
            return chunk_grps, _parse_standard_guided_response(res.parsedJson)

        chunk_results = await asyncio.gather(*(_call_chunk(ch) for ch in chunks))

        matched_by_gid: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        none_candidates: list[dict[str, Any]] = []

        for chunk_grps, parsed in chunk_results:
            if parsed["status"] == "MATCH":
                matched_grp = _match_canonical_in_chunk(parsed["matchedCanonical"], chunk_grps)
                if matched_grp is not None:
                    prev = matched_by_gid.get(matched_grp["id"])
                    if prev is None or parsed["confidence"] > prev[1]["confidence"]:
                        matched_by_gid[matched_grp["id"]] = (matched_grp, parsed)
                else:
                    # Hallucinated canonical not in chunk -> downgrade to NONE if clean term exists
                    if not is_placeholder_value(parsed["term"]) or not is_placeholder_value(parsed["suggestedCanonical"]):
                        none_candidates.append(parsed)
            elif parsed["status"] == "NONE":
                if not is_placeholder_value(parsed["term"]) or not is_placeholder_value(parsed["suggestedCanonical"]):
                    none_candidates.append(parsed)

        tie_breaker_called = False
        chosen_group: dict[str, Any] | None = None
        chosen_parsed: dict[str, Any] | None = None

        if len(matched_by_gid) == 1:
            chosen_group, chosen_parsed = next(iter(matched_by_gid.values()))
        elif len(matched_by_gid) >= 2:
            tie_breaker_called = True
            winners_sorted = sorted(
                matched_by_gid.values(),
                key=lambda pair: str(pair[0]["groupCode"]),
            )
            winner_groups = [pair[0] for pair in winners_sorted]
            winner_canonicals = [str(g["canonicalName"]) for g in winner_groups]
            tb_sys = build_standard_guided_system_prompt(attr, winner_canonicals, is_tiebreaker=True)
            total_llm_calls += 1
            llm_calls_here += 1
            tb_res = await model_client.chat_completion(
                static_system_prompt=tb_sys,
                user_content=f"Product Text:\n{user_input_text or '(empty text)'}",
                tier=model_tier,  # type: ignore[arg-type]
                thinking=False,
                expect_json=True,
            )
            tb_parsed = _parse_standard_guided_response(tb_res.parsedJson)
            if tb_parsed["status"] == "MATCH":
                tb_match = _match_canonical_in_chunk(tb_parsed["matchedCanonical"], winner_groups)
                if tb_match is not None:
                    chosen_group = tb_match
                    # Prefer tie-breaker's clean term, falling back to winning chunk's term
                    orig_parsed = matched_by_gid[tb_match["id"]][1]
                    if not tb_parsed["term"] and orig_parsed.get("term"):
                        tb_parsed["term"] = orig_parsed["term"]
                    chosen_parsed = tb_parsed
            elif tb_parsed["status"] == "NONE":
                if not is_placeholder_value(tb_parsed["term"]) or not is_placeholder_value(tb_parsed["suggestedCanonical"]):
                    none_candidates.insert(0, tb_parsed)

        auto_alias_added = False
        auto_alias_term: str | None = None

        if chosen_group is not None and chosen_parsed is not None:
            # Follow any merge redirect defensively
            resolved = store.resolve_group_redirect(chosen_group["id"]) or chosen_group
            raw_term = chosen_parsed.get("term") or resolved["canonicalName"]
            conf = float(chosen_parsed.get("confidence", 0.9))

            # Anti-pollution auto-alias writeback + atomic hit_count increment
            if auto_alias_enabled and is_clean_auto_alias(
                chosen_parsed.get("term"),
                confidence=conf,
                max_len=auto_alias_max_len,
            ):
                alias_obj, newly_added = store.upsert_alias_and_hit(
                    profile_id=profile_id,
                    attr_code=code,
                    scope_key=scope_key,
                    group_id=resolved["id"],
                    raw_alias=str(chosen_parsed["term"]).strip(),
                    source="auto_llm",
                    create_if_missing=True,
                )
                if newly_added and alias_obj is not None:
                    auto_alias_added = True
                    auto_alias_term = alias_obj["rawAlias"]
            else:
                # Still track hit_count if term matches an existing alias on this group (no new alias created)
                probe = chosen_parsed.get("term") or resolved["canonicalName"]
                if probe and not is_placeholder_value(probe):
                    store.upsert_alias_and_hit(
                        profile_id=profile_id,
                        attr_code=code,
                        scope_key=scope_key,
                        group_id=resolved["id"],
                        raw_alias=str(probe).strip(),
                        source="auto_llm",
                        create_if_missing=False,
                    )

            return {
                "status": "ok",
                "rawValue": raw_term,
                "normalizedValue": resolved["canonicalName"],
                "parsedValue": resolved["canonicalName"],
                "evidence": str(raw_term or ""),
                "confidence": conf,
                "group": resolved,
                "path": "standard_guided_tiebreak" if tie_breaker_called else "standard_guided",
                "chunkCount": len(chunks),
                "candidateGroupCount": len(active_groups),
                "tieBreakerCalled": tie_breaker_called,
                "autoAliasAdded": auto_alias_added,
                "autoAliasTerm": auto_alias_term,
                "llmCallCount": llm_calls_here,
                "created": False,
            }

        # 0 chunks matched -> inspect NONE vs MISSING
        if not none_candidates:
            return {
                "status": "missing",
                "rawValue": None,
                "normalizedValue": None,
                "parsedValue": None,
                "evidence": "",
                "confidence": 0.0,
                "group": None,
                "path": "missing",
                "chunkCount": len(chunks),
                "candidateGroupCount": len(active_groups),
                "tieBreakerCalled": tie_breaker_called,
                "autoAliasAdded": False,
                "autoAliasTerm": None,
                "llmCallCount": llm_calls_here,
                "created": False,
            }

        # Pick best NONE candidate with clean non-placeholder term
        none_candidates.sort(key=lambda c: float(c.get("confidence", 0.0)), reverse=True)
        best_none = none_candidates[0]
        raw_term = str(best_none.get("term") or best_none.get("suggestedCanonical") or "").strip()
        suggested = str(best_none.get("suggestedCanonical") or raw_term).strip()
        if is_placeholder_value(raw_term) and is_placeholder_value(suggested):
            return {
                "status": "missing",
                "rawValue": None,
                "normalizedValue": None,
                "parsedValue": None,
                "evidence": "",
                "confidence": 0.0,
                "group": None,
                "path": "missing",
                "chunkCount": len(chunks),
                "candidateGroupCount": len(active_groups),
                "tieBreakerCalled": tie_breaker_called,
                "autoAliasAdded": False,
                "autoAliasTerm": None,
                "llmCallCount": llm_calls_here,
                "created": False,
            }
        if is_placeholder_value(raw_term):
            raw_term = suggested
        if is_placeholder_value(suggested):
            suggested = raw_term

        # Re-check pi_attr_aliases BEFORE creating any new group!
        for probe_val in dict.fromkeys(v for v in (raw_term, suggested) if v and not is_placeholder_value(v)):
            recheck_hit = store.lookup_alias(
                profile_id,
                code,
                scope_key,
                normalize_alias_key(probe_val),
                record_hit=True,
            )
            if recheck_hit is not None:
                return {
                    "status": "ok",
                    "rawValue": raw_term,
                    "normalizedValue": recheck_hit["canonicalName"],
                    "parsedValue": recheck_hit["canonicalName"],
                    "evidence": raw_term,
                    "confidence": float(best_none.get("confidence", 0.85)),
                    "group": recheck_hit,
                    "path": "dict_recheck_hit",
                    "chunkCount": len(chunks),
                    "candidateGroupCount": len(active_groups),
                    "tieBreakerCalled": tie_breaker_called,
                    "autoAliasAdded": False,
                    "autoAliasTerm": None,
                    "llmCallCount": llm_calls_here,
                    "created": False,
                }

        # Still missing in alias dict -> atomically create new group
        norm_term = normalize_alias_key(raw_term)
        grp, created = store.create_group_for_value_atomic(
            profile_id=profile_id,
            attr_code=code,
            scope_key=scope_key,
            raw_value=raw_term,
            normalized_alias=norm_term,
            canonical_name=suggested,
            status=new_status,
            alias_source="auto_new",
        )
        path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_recheck_hit"
        return {
            "status": "ok",
            "rawValue": raw_term,
            "normalizedValue": grp["canonicalName"],
            "parsedValue": grp["canonicalName"],
            "evidence": raw_term,
            "confidence": float(best_none.get("confidence", 0.85)),
            "group": grp,
            "path": path,
            "chunkCount": len(chunks),
            "candidateGroupCount": len(active_groups),
            "tieBreakerCalled": tie_breaker_called,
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
        llm_calls_start = total_llm_calls

        # ==================================================================
        # Strategy 1: standard_guided
        # ==================================================================
        if strategy == "standard_guided":
            # 1a. Source-field dictionary fast-path (0 LLM calls!)
            if source_val is not None:
                vals_to_check = source_val if isinstance(source_val, list) else [source_val]
                if not attr.get("multiValue"):
                    vals_to_check = vals_to_check[:1]
                dict_hits: list[tuple[str, dict[str, Any]]] = []
                all_hit = True
                for sv in vals_to_check:
                    sv_str = str(sv).strip()
                    hit = store.lookup_alias(
                        profile_id,
                        code,
                        scope_key,
                        normalize_alias_key(sv_str),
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

            # 1b. Chunked 2B standard_guided matching (with source_val context if present)
            eff_input = clean_text
            if source_val is not None and matched_field:
                sv_fmt = ", ".join(str(x) for x in source_val) if isinstance(source_val, list) else str(source_val)
                if sv_fmt not in eff_input:
                    eff_input = f"{matched_field}: {sv_fmt}\n{eff_input}".strip()

            sg_res = await _run_standard_guided_llm(
                attr=attr,
                scope_key=scope_key,
                user_input_text=eff_input,
            )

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
                vlm_out = await _run_single_attr_vlm(attr)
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
                            "autoAliasAdded": False,
                            "autoAliasTerm": None,
                            "llmCallCount": sg_res["llmCallCount"],
                            "created": False,
                        }
                    else:
                        vis_context = f"Visual attribute observation ({attr['label']}): {vis_str}\n{clean_text}".strip()
                        sg_vis = await _run_standard_guided_llm(
                            attr=attr,
                            scope_key=scope_key,
                            user_input_text=vis_context,
                        )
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
                "autoAliasAdded": sg_res["autoAliasAdded"],
                "autoAliasTerm": sg_res["autoAliasTerm"],
                "sourceField": matched_field,
                "imageSupplemented": image_supplemented,
                "llmCalled": (total_llm_calls - llm_calls_start) > 0,
                "llmCallCount": total_llm_calls - llm_calls_start,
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

            if source_val is not None:
                raw_code_val = source_val[0] if isinstance(source_val, list) else source_val
                evidence = f"源字段 {matched_field}: {raw_code_val}"
                confidence = 1.0
                source = "source_field"
            else:
                sys_prompt = build_exact_code_system_prompt(attr)
                total_llm_calls += 1
                res = await model_client.chat_completion(
                    static_system_prompt=sys_prompt,
                    user_content=f"Product Text:\n{clean_text or '(empty text)'}",
                    tier=model_tier,  # type: ignore[arg-type]
                    thinking=False,
                    expect_json=True,
                )
                obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
                st = str(obj.get("status") or "MISSING").strip().upper()
                cand_code = obj.get("code") if "code" in obj else obj.get("rawValue")
                if st != "MISSING" and not is_placeholder_value(cand_code):
                    raw_code_val = str(cand_code).strip()
                    evidence = str(obj.get("evidence") or raw_code_val).strip()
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

            # On-demand VLM image supplement (e.g. OCR watch dial / engraved serial code)
            if clean_images and _should_trigger_image(attr, attributes_out[code]):
                vlm_out = await _run_single_attr_vlm(attr)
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
                    "llmCalled": (total_llm_calls - llm_calls_start) > 0,
                    "llmCallCount": total_llm_calls - llm_calls_start,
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
                "llmCalled": (total_llm_calls - llm_calls_start) > 0,
                "llmCallCount": total_llm_calls - llm_calls_start,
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
            raw_val = source_val
            evidence = f"源字段 {matched_field}: {source_val}"
            confidence = 1.0
            source = "source_field"
        else:
            sys_prompt = build_raw_only_system_prompt(attr)
            total_llm_calls += 1
            res = await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=f"Product Text:\n{clean_text or '(empty text)'}",
                tier=model_tier,  # type: ignore[arg-type]
                thinking=False,
                expect_json=True,
            )
            obj = res.parsedJson if isinstance(res.parsedJson, dict) else {}
            st = str(obj.get("status") or "MISSING").strip().upper()
            cand_raw = obj.get("rawValue") if "rawValue" in obj else obj.get("value")
            evidence = str(obj.get("evidence") or "").strip()
            if st != "MISSING" and cand_raw is not None and not (isinstance(cand_raw, str) and is_placeholder_value(cand_raw)):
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
            vlm_out = await _run_single_attr_vlm(attr)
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
            "llmCalled": (total_llm_calls - llm_calls_start) > 0,
            "llmCallCount": total_llm_calls - llm_calls_start,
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
