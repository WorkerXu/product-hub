"""Step 1 (Text Extraction + Open-Schema Discovery) & Step 2 (On-Demand Multi-Image Supplement)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from product_intel.image_prep import compute_image_ref_fingerprint, prepare_images
from product_intel.model_client import ModelClient
from product_intel.parsers import normalize_alias_key, parse_attribute_value, slugify_code


_BARE_NUMBER_RE = re.compile(r"^[-+]?\d+(?:,\d{3})*(?:\.\d+)?$")
_EVIDENCE_NUM_UNIT_RE = re.compile(
    r"(?P<num>[-+]?\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<unit>[a-zA-Z%°℃℉µμ\u4e00-\u9fff/·^0-9]+)"
)


def _recover_numeric_unit_from_evidence(attr: dict[str, Any], raw_val: Any, evidence: str) -> Any:
    """If the LLM returned a bare number (e.g. 33) while evidence has the original unit (e.g. '33cm'), keep the unit."""
    if attr.get("valueType") != "numeric" or not evidence:
        return raw_val
    bare_num: float | None = None
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        bare_num = float(raw_val)
    elif isinstance(raw_val, str) and _BARE_NUMBER_RE.match(raw_val.strip()):
        try:
            bare_num = float(raw_val.strip().replace(",", ""))
        except ValueError:
            return raw_val
    else:
        return raw_val

    for m in _EVIDENCE_NUM_UNIT_RE.finditer(evidence):
        try:
            ev_num = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        if abs(ev_num - bare_num) < 1e-6:
            return f"{m.group('num')}{m.group('unit')}"
    return raw_val


def compute_content_hash(
    *,
    profile_id: str,
    profile_version: int,
    text: str,
    images: list[str],
    item: dict[str, Any] | None = None,
) -> str:
    img_fps = [compute_image_ref_fingerprint(ref) for ref in images if str(ref or "").strip()]
    payload: dict[str, Any] = {
        "profileId": profile_id,
        "profileVersion": int(profile_version),
        "text": text or "",
        "images": img_fps,
    }
    if item is not None:
        payload["item"] = item
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _serialize_attr_schema(attr: dict[str, Any], *, include_visual: bool = False) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "code": attr["code"],
        "label": attr["label"],
        "valueType": attr.get("valueType", "text"),
        "required": bool(attr.get("required")),
        "multiValue": bool(attr.get("multiValue")),
    }
    if attr.get("description"):
        spec["description"] = attr["description"]
    if attr.get("extractionHint"):
        spec["extractionHint"] = attr["extractionHint"]
    parse_cfg = attr.get("parseConfig") or {}
    if parse_cfg:
        spec["parseConfig"] = parse_cfg
    if include_visual:
        img_cfg = attr.get("imageConfig") or {}
        if img_cfg.get("visualHint"):
            spec["visualHint"] = img_cfg["visualHint"]
        if img_cfg.get("requiresOcr"):
            spec["requiresOcr"] = True
    return spec


def build_text_extraction_system_prompt(profile: dict[str, Any], enabled_attrs: list[dict[str, Any]]) -> str:
    """Deterministic prefix-cache friendly system prompt for Step 1 text extraction."""
    sorted_attrs = sorted(enabled_attrs, key=lambda a: (int(a.get("sortOrder", 0)), str(a["code"])))
    schema_json = json.dumps(
        [_serialize_attr_schema(a, include_visual=False) for a in sorted_attrs],
        ensure_ascii=False,
        sort_keys=True,
    )
    discover = bool(profile.get("discoverUndiscovered", True))
    ignored = sorted({str(k).strip() for k in (profile.get("ignoredDiscoveryKeys") or []) if str(k).strip()})

    lines = [
        "You are a precise e-commerce product attribute extraction engine.",
        "Extract ONLY attributes supported by the input product text. Never guess or fabricate missing values.",
        "For numeric attributes, ALWAYS return rawValue as a string preserving the exact original number AND unit from the text (e.g. \"33cm\", \"33mm\"); never drop or convert units yourself.",
        "For composite attributes with subFields, you may return either an object mapping subField keys or the verbatim dimension/composite phrase.",
        "For multiValue attributes, return an array of values (or null if absent).",
        "Return STRICT JSON matching this exact top-level structure:",
        '{"attributes": {"<attr_code>": {"rawValue": <string|number|object|array|null>, "evidence": "<exact quote from text>", "confidence": <0.0-1.0>, "status": "ok"|"missing"|"ambiguous"}}, "discoveredAttributes": [{"suggestedCode": "<ascii_snake_case_e.g._strap_material>", "suggestedLabel": "<concise label>", "rawValue": "<value>", "evidence": "<quote>", "reason": "<why useful>"}]}',
        "",
        "Configured Attribute Schema (sorted deterministically):",
        schema_json,
    ]
    if discover:
        lines.append("")
        lines.append(
            "Open-Schema Discovery ENABLED: In `discoveredAttributes`, report meaningful product traits explicitly mentioned "
            "in the text that are NOT already covered by the Configured Attribute Schema."
        )
        if ignored:
            lines.append(
                f"Do NOT report any attribute matching these ignored keys/labels: {json.dumps(ignored, ensure_ascii=False)}"
            )
    else:
        lines.append("")
        lines.append("Open-Schema Discovery DISABLED: Always return `discoveredAttributes`: [].")
    return "\n".join(lines)


def build_image_supplement_system_prompt(
    profile: dict[str, Any],
    triggered_attrs: list[dict[str, Any]],
) -> str:
    """Prefix-cache friendly multimodal system prompt with explicit anti-hallucination rules."""
    sorted_attrs = sorted(triggered_attrs, key=lambda a: (int(a.get("sortOrder", 0)), str(a["code"])))
    schema_json = json.dumps(
        [_serialize_attr_schema(a, include_visual=True) for a in sorted_attrs],
        ensure_ascii=False,
        sort_keys=True,
    )
    discover = bool(profile.get("discoverUndiscovered", True))
    ignored = sorted({str(k).strip() for k in (profile.get("ignoredDiscoveryKeys") or []) if str(k).strip()})

    lines = [
        "You are a precise multimodal e-commerce visual attribute supplement engine.",
        "CRITICAL ANTI-HALLUCINATION RULE: Report only text that is clearly legible and attributes clearly visible; "
        "leave unclear/unseen fields null. Never overwrite high-confidence text-extracted non-visual specs.",
        "Inspect ALL provided product images carefully. Only fill attributes listed in Triggered Target Attributes below.",
        "Return STRICT JSON matching:",
        '{"attributes": {"<attr_code>": {"rawValue": <value|null>, "imageIndex": <0-based int>, "evidence": "<visual cue or legible text>", "confidence": <0.0-1.0>, "status": "ok"|"missing"|"ambiguous"}}, "discoveredAttributes": [{"suggestedCode": "<snake_case>", "suggestedLabel": "<label>", "rawValue": "<value>", "imageIndex": <int>, "evidence": "<visual cue>", "reason": "<why useful>"}]}',
        "",
        "Triggered Target Attributes:",
        schema_json,
    ]
    if discover:
        lines.append("")
        lines.append(
            "If an important clearly visible trait is NOT in the profile schema, you may add it to `discoveredAttributes`."
        )
        if ignored:
            lines.append(f"Ignored discovery keys/labels (skip these): {json.dumps(ignored, ensure_ascii=False)}")
    else:
        lines.append("")
        lines.append("Always return `discoveredAttributes`: [].")
    return "\n".join(lines)


def _normalize_discovered_list(
    raw_list: Any,
    *,
    source: str,
    existing_keys: set[str],
    ignored_keys: set[str],
) -> list[dict[str, Any]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        raw_code = str(entry.get("suggestedCode") or entry.get("code") or entry.get("suggestedLabel") or "").strip()
        raw_label = str(entry.get("suggestedLabel") or entry.get("label") or raw_code).strip()
        if not raw_code and not raw_label:
            continue
        code = slugify_code(raw_code or raw_label, fallback="discovered")
        if (
            code in seen_codes
            or normalize_alias_key(code) in existing_keys
            or normalize_alias_key(raw_label) in existing_keys
            or normalize_alias_key(code) in ignored_keys
            or normalize_alias_key(raw_label) in ignored_keys
        ):
            continue
        raw_val = entry.get("rawValue")
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue
        seen_codes.add(code)
        evidence = str(entry.get("evidence") or "").strip()
        if source == "image" and entry.get("imageIndex") is not None:
            idx = entry.get("imageIndex")
            if evidence and f"图{int(idx) + 1}" not in evidence and f"image {idx}" not in evidence.lower():
                evidence = f"[图{int(idx) + 1}] {evidence}"
        out.append(
            {
                "suggestedCode": code,
                "suggestedLabel": raw_label or code,
                "rawValue": raw_val,
                "evidence": evidence,
                "source": source,
                "reason": str(entry.get("reason") or "").strip(),
            }
        )
    return out


def _should_trigger_image(attr: dict[str, Any], extracted: dict[str, Any]) -> bool:
    policy = str(attr.get("imagePolicy") or "never").strip().lower()
    if policy == "never":
        return False
    if policy == "always":
        return True
    status = str(extracted.get("status") or "missing")
    raw_val = extracted.get("rawValue")
    is_missing = status == "missing" or raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()) or (isinstance(raw_val, list) and len(raw_val) == 0)
    if policy == "on_missing":
        return is_missing
    if policy == "on_ambiguous":
        if is_missing or status in ("ambiguous", "unit_suspect"):
            return True
        img_cfg = attr.get("imageConfig") or {}
        min_conf = float(img_cfg.get("minConfidence", 0.6))
        conf = float(extracted.get("confidence") or 0.0)
        return conf < min_conf
    return False


async def extract_attributes_with_image_supplement(
    *,
    profile: dict[str, Any],
    enabled_attrs: list[dict[str, Any]],
    text: str,
    images: list[str],
    model_client: ModelClient,
) -> dict[str, Any]:
    """Run Step 1 (Text Extraction + Discovery) and Step 2 (On-Demand Multi-Image Supplement)."""
    existing_keys = {normalize_alias_key(a["code"]) for a in enabled_attrs} | {
        normalize_alias_key(a["label"]) for a in enabled_attrs
    }
    ignored_keys = {normalize_alias_key(k) for k in (profile.get("ignoredDiscoveryKeys") or []) if str(k).strip()}

    # Step 1: Text extraction
    step1_tier = "advanced" if any(
        str((a.get("parseConfig") or {}).get("modelTier") or "") == "advanced" for a in enabled_attrs
    ) else "default"

    text_sys_prompt = build_text_extraction_system_prompt(profile, enabled_attrs)
    text_user_prompt = f"Product Text:\n{text.strip() or '(empty text)'}"

    step1_res = await model_client.chat_completion(
        static_system_prompt=text_sys_prompt,
        user_content=text_user_prompt,
        tier=step1_tier,
        thinking=False,
        expect_json=True,
    )
    step1_json = step1_res.parsedJson if isinstance(step1_res.parsedJson, dict) else {}
    raw_attrs_map = step1_json.get("attributes") if isinstance(step1_json.get("attributes"), dict) else step1_json

    attributes_out: dict[str, dict[str, Any]] = {}
    for attr in enabled_attrs:
        code = attr["code"]
        entry = raw_attrs_map.get(code)
        if isinstance(entry, dict) and ("rawValue" in entry or "value" in entry or "status" in entry):
            raw_val = entry.get("rawValue") if "rawValue" in entry else entry.get("value")
            evidence = str(entry.get("evidence") or "").strip()
            try:
                confidence = float(entry.get("confidence", 0.9 if raw_val is not None else 0.0))
            except (TypeError, ValueError):
                confidence = 0.0
            llm_status = str(entry.get("status") or "").strip().lower() or None
        else:
            raw_val = entry
            evidence = ""
            confidence = 0.85 if raw_val is not None else 0.0
            llm_status = None

        effective_raw_val = _recover_numeric_unit_from_evidence(attr, raw_val, evidence)
        parsed = parse_attribute_value(attr, effective_raw_val, llm_status=llm_status)
        attributes_out[code] = {
            "code": code,
            "label": attr["label"],
            "valueType": attr.get("valueType", "text"),
            "rawValue": parsed["rawValue"],
            "normalizedValue": parsed["normalizedValue"],
            "parsedValue": parsed["parsedValue"],
            "evidence": evidence,
            "confidence": round(max(0.0, min(1.0, confidence)), 4),
            "source": "text",
            "status": parsed["status"],
            "warning": parsed.get("warning"),
        }

    discoveries: list[dict[str, Any]] = []
    if profile.get("discoverUndiscovered", True):
        discoveries.extend(
            _normalize_discovered_list(
                step1_json.get("discoveredAttributes"),
                source="text",
                existing_keys=existing_keys,
                ignored_keys=ignored_keys,
            )
        )

    step1_trace: dict[str, Any] = {
        "model": step1_res.model,
        "tier": step1_res.tier,
        "thinkingMode": step1_res.thinkingMode,
        "latencyMs": step1_res.latencyMs,
        "retriedForTruncation": step1_res.retriedForTruncation,
        "usage": step1_res.usage,
        "extractedCount": sum(1 for a in attributes_out.values() if a["status"] != "missing"),
        "missingCodes": [c for c, a in attributes_out.items() if a["status"] == "missing"],
        "ambiguousCodes": [c for c, a in attributes_out.items() if a["status"] in ("ambiguous", "unit_suspect")],
    }

    # Step 2: On-demand multi-image supplement
    triggered_attrs = [a for a in enabled_attrs if _should_trigger_image(a, attributes_out[a["code"]])]
    clean_images = [str(ref).strip() for ref in (images or []) if str(ref or "").strip()]
    step2_trace: dict[str, Any] = {
        "triggered": False,
        "reason": "no_triggered_attributes" if not triggered_attrs else ("no_images_provided" if not clean_images else "triggered"),
        "triggeredAttrCodes": [a["code"] for a in triggered_attrs],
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

    if triggered_attrs and clean_images:
        needs_ocr = any(bool((a.get("imageConfig") or {}).get("requiresOcr")) for a in triggered_attrs)
        budget_mode = "ocr" if needs_ocr else "standard"
        image_budget = (model_client.settings or {}).get("imageBudget") or {}
        prepared_imgs, img_errors = await prepare_images(
            clean_images,
            budget_mode=budget_mode,
            image_budget=image_budget,
        )
        step2_trace["budgetMode"] = budget_mode
        step2_trace["imageErrors"] = img_errors
        step2_trace["processedImages"] = [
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
        step2_trace["imageCount"] = len(prepared_imgs)

        if not prepared_imgs:
            step2_trace["reason"] = "all_images_failed_to_load"
        else:
            step2_trace["triggered"] = True
            step2_sys = build_image_supplement_system_prompt(profile, triggered_attrs)
            # Summarize Step 1 context so visual model avoids contradicting high-confidence text specs
            step1_summary = {
                code: {
                    "rawValue": val["rawValue"],
                    "status": val["status"],
                    "confidence": val["confidence"],
                }
                for code, val in attributes_out.items()
            }
            user_parts: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": img.dataUrl}} for img in prepared_imgs
            ]
            user_parts.append(
                {
                    "type": "text",
                    "text": (
                        f"Original Text Snippet:\n{(text or '').strip()[:1200]}\n\n"
                        f"Step 1 Text Extraction Summary (do NOT overwrite high-confidence non-triggered specs):\n"
                        f"{json.dumps(step1_summary, ensure_ascii=False)}\n\n"
                        f"Target attributes to visually supplement: {[a['code'] for a in triggered_attrs]}"
                    ),
                }
            )

            adv_cfg = (model_client.settings or {}).get("advancedModel") or {}
            use_advanced = bool(adv_cfg.get("enabled")) and (
                needs_ocr
                or any(str((a.get("imageConfig") or {}).get("modelTier") or "") == "advanced" for a in triggered_attrs)
            )
            step2_tier = "advanced" if use_advanced else "default"
            use_thinking = (
                bool(adv_cfg.get("enableThinking", True))
                if use_advanced
                else (needs_ocr and bool(image_budget.get("useThinkingForOcr", True)))
            )

            step2_res = await model_client.chat_completion(
                static_system_prompt=step2_sys,
                user_content=user_parts,
                tier=step2_tier,
                thinking=use_thinking,
                expect_json=True,
            )
            step2_json = step2_res.parsedJson if isinstance(step2_res.parsedJson, dict) else {}
            vis_attrs = step2_json.get("attributes") if isinstance(step2_json.get("attributes"), dict) else step2_json

            triggered_map = {a["code"]: a for a in triggered_attrs}
            filled_codes: list[str] = []
            for code, attr in triggered_map.items():
                entry = vis_attrs.get(code)
                if entry is None:
                    continue
                if isinstance(entry, dict) and ("rawValue" in entry or "value" in entry or "status" in entry):
                    raw_val = entry.get("rawValue") if "rawValue" in entry else entry.get("value")
                    ev = str(entry.get("evidence") or "").strip()
                    img_idx = entry.get("imageIndex")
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
                        conf = float(entry.get("confidence", 0.85 if raw_val is not None else 0.0))
                    except (TypeError, ValueError):
                        conf = 0.85
                    llm_status = str(entry.get("status") or "").strip().lower() or None
                else:
                    raw_val = entry
                    ev = "[图1] 视觉识别"
                    conf = 0.85
                    llm_status = None

                effective_raw_val = _recover_numeric_unit_from_evidence(attr, raw_val, ev)
                parsed = parse_attribute_value(attr, effective_raw_val, llm_status=llm_status)
                if parsed["status"] == "missing":
                    continue
                attributes_out[code] = {
                    "code": code,
                    "label": attr["label"],
                    "valueType": attr.get("valueType", "text"),
                    "rawValue": parsed["rawValue"],
                    "normalizedValue": parsed["normalizedValue"],
                    "parsedValue": parsed["parsedValue"],
                    "evidence": ev or "[图1] 视觉补抽",
                    "confidence": round(max(0.0, min(1.0, conf)), 4),
                    "source": "image",
                    "status": parsed["status"],
                    "warning": parsed.get("warning"),
                }
                filled_codes.append(code)

            if profile.get("discoverUndiscovered", True):
                seen_disc = {d["suggestedCode"] for d in discoveries}
                for d in _normalize_discovered_list(
                    step2_json.get("discoveredAttributes"),
                    source="image",
                    existing_keys=existing_keys,
                    ignored_keys=ignored_keys,
                ):
                    if d["suggestedCode"] not in seen_disc:
                        seen_disc.add(d["suggestedCode"])
                        discoveries.append(d)

            step2_trace.update(
                {
                    "filledAttrCodes": filled_codes,
                    "model": step2_res.model,
                    "tier": step2_res.tier,
                    "thinkingMode": step2_res.thinkingMode,
                    "latencyMs": step2_res.latencyMs,
                    "retriedForTruncation": step2_res.retriedForTruncation,
                    "usage": step2_res.usage,
                }
            )

    return {
        "attributes": attributes_out,
        "discoveredAttributes": discoveries,
        "step1Trace": step1_trace,
        "step2Trace": step2_trace,
    }
