"""Domain-agnostic V4 structured-read + single-pass 9B pure-text joint extractor + CPU auditor.

Zero hardcoded product categories, brands, materials, or style terms. Every field
contract, unit table, refinement family, negative-evidence rule, and coarse-category
derivation dictionary is supplied by the compiled V4 profile.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from product_intel.model_client import ModelClient
from product_intel.parsers import normalize_alias_key
from product_intel.v4_parsers import (
    apply_text_cleaners,
    check_refinement_relation,
    derive_coarse_category,
    is_coarse_value,
    is_explicit_other,
    is_unknown_value,
    nfkc_clean,
    normalize_loose,
    parse_composite_axis_columns,
    parse_decimal_measure,
    parse_identifier_value,
    parse_multi_value_slot,
    parse_pattern_value,
    verify_span_in_fields,
)
from product_intel.v4_profile import CompiledBranch, CompiledV4Profile
from product_intel.v4_router import format_listing_for_prompt


def _parse_slot_value(
    attr: dict[str, Any],
    raw_val: Any,
    compiled: CompiledV4Profile,
    *,
    span: str = "",
    source_field: str = "",
    implied_unit: str = "",
    parent_values: list[str] | None = None,
    from_structured: bool = False,
) -> dict[str, Any]:
    """Dispatch deterministic CPU parsing strictly from attr valueType & parseConfig."""
    pcfg = attr.get("parseConfig") or {}
    vtype = str(attr.get("valueType") or "text").strip().lower()
    multi = bool(attr.get("multiValue"))

    if multi:
        vals = parse_multi_value_slot(
            raw_val,
            pcfg,
            unknown_sentinels=compiled.unknown_sentinels,
            default_negative_sentinels=compiled.default_negative_sentinels,
            explicit_other_tokens=compiled.explicit_other_tokens,
        )
        if not vals:
            return {"status": "missing", "value": None, "values": [], "parsedValue": [], "warning": "empty_multi"}
        return {"status": "ok", "value": vals, "values": vals, "parsedValue": vals, "warning": None}

    if is_unknown_value(
        raw_val,
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        attr_parse_cfg=pcfg,
    ):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": "unknown_sentinel"}

    if is_explicit_other(raw_val, compiled.explicit_other_tokens):
        return {"status": "explicit_other", "value": None, "values": [], "parsedValue": None, "warning": "explicit_other"}

    measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
    if measure_kind in ("scalar", "multi_axis") or vtype == "numeric":
        res = parse_decimal_measure(raw_val, pcfg, implied_unit=implied_unit)
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    if measure_kind == "pattern":
        res = parse_pattern_value(raw_val, pcfg)
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    if vtype == "identifier":
        res = parse_identifier_value(raw_val, pcfg, from_structured=from_structured)
        if res["status"] == "ok":
            return {
                "status": "ok",
                "value": res["value"],
                "values": [res["value"]],
                "parsedValue": res.get("parsedValue"),
                "warning": None,
            }
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}

    res = apply_text_cleaners(raw_val, pcfg, parent_values=parent_values, span=span, source_field=source_field)
    if res["status"] != "ok" or not res.get("value"):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": res.get("warning")}
    if is_unknown_value(
        res["value"],
        unknown_sentinels=compiled.unknown_sentinels,
        default_negative_sentinels=compiled.default_negative_sentinels,
        attr_parse_cfg=pcfg,
    ):
        return {"status": "missing", "value": None, "values": [], "parsedValue": None, "warning": "unknown_after_clean"}
    return {
        "status": "ok",
        "value": res["value"],
        "values": [res["value"]],
        "parsedValue": res.get("parsedValue"),
        "warning": None,
    }


def _extract_structured_candidates(
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    raw_item: dict[str, Any] | None,
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    binding: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Read direct structured fields & nested KV entries according to attribute & dataset contracts.

    Returns `(candidates_by_code, consumed_fields)`.
    Each candidate entry carries `locked: bool` (False means refinable by 9B text pass).
    """
    candidates: dict[str, dict[str, Any]] = {}
    consumed_fields: set[str] = set()
    contracts = (binding or {}).get("fieldContracts") or {}
    comp_axis_contracts = contracts.get("compositeAxisContracts") or {}

    # Build normalized nested lookup preserving field path
    nested_lookup: dict[str, tuple[str, str]] = {}
    for fk, fv in field_texts.items():
        if "." in fk:
            leaf = fk.rsplit(".", 1)[-1]
            nk = normalize_alias_key(leaf)
            if nk and nk not in nested_lookup:
                nested_lookup[nk] = (fk, fv)
    for nk_raw, nv in nested_kv.items():
        nk = normalize_alias_key(nk_raw)
        if nk and nk not in nested_lookup:
            nested_lookup[nk] = (nk_raw, nv)

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        struct_mode = str(pcfg.get("structuredMode") or "lock").strip().lower()
        if struct_mode == "none":
            continue

        # 1. Check dataset compositeAxisContracts (e.g. separate numeric axis columns with declared impliedUnit)
        if isinstance(raw_item, dict) and code in comp_axis_contracts:
            acontract = comp_axis_contracts[code]
            allowed_branches = acontract.get("branchCategories") or []
            if not allowed_branches or branch.route_canonical_name in allowed_branches:
                axis_res = parse_composite_axis_columns(raw_item, acontract, pcfg)
                if axis_res is not None and axis_res.get("status") == "ok":
                    src_fields = axis_res.get("sourceFields") or []
                    consumed_fields.update(src_fields)
                    candidates[code] = {
                        "status": "ok",
                        "rawValue": axis_res.get("rawSpan"),
                        "value": axis_res["value"],
                        "values": [axis_res["value"]],
                        "parsedValue": axis_res.get("parsedValue"),
                        "source": "structured",
                        "sourceField": "+".join(src_fields),
                        "span": str(axis_res.get("rawSpan") or ""),
                        "locked": True,
                    }
                    continue

        # 2. Check direct top-level sourceFieldHints / preferFieldOrder
        hint_fields = list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
        found_raw: Any = None
        found_field: str = ""

        if isinstance(raw_item, dict):
            for hf in hint_fields:
                fk = str(hf).strip()
                if not fk or fk not in raw_item:
                    continue
                val = raw_item.get(fk)
                if is_unknown_value(
                    val,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ):
                    continue
                if is_explicit_other(val, compiled.explicit_other_tokens):
                    continue
                parsed = _parse_slot_value(attr, val, compiled, span=nfkc_clean(val), source_field=fk, from_structured=True)
                if parsed["status"] == "ok":
                    found_raw = val
                    found_field = fk
                    break

        # 3. Check nestedKeyAliases in flattened nested maps / labeled text fields
        if found_raw is None:
            for alias in pcfg.get("nestedKeyAliases") or []:
                hit = nested_lookup.get(normalize_alias_key(str(alias)))
                if hit is None:
                    continue
                fk, fv = hit
                if is_unknown_value(
                    fv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ):
                    continue
                if is_explicit_other(fv, compiled.explicit_other_tokens):
                    continue
                parsed = _parse_slot_value(attr, fv, compiled, span=fv, source_field=fk, from_structured=True)
                if parsed["status"] == "ok":
                    found_raw = fv
                    found_field = fk
                    break

        if found_raw is None:
            continue

        parsed = _parse_slot_value(attr, found_raw, compiled, span=nfkc_clean(found_raw), source_field=found_field, from_structured=True)
        if parsed["status"] != "ok":
            continue

        consumed_fields.add(found_field)
        val_out = parsed["value"]
        # Determine lock vs refinable purely from config (`coarseValues` keeps coarse terms open for text refinement)
        is_scalar_str = isinstance(val_out, str)
        coarse_flag = is_scalar_str and is_coarse_value(val_out, pcfg)
        should_lock = (struct_mode in ("lock", "refinable")) and not coarse_flag

        candidates[code] = {
            "status": "ok",
            "rawValue": found_raw,
            "value": val_out,
            "values": parsed["values"],
            "parsedValue": parsed.get("parsedValue"),
            "source": "structured",
            "sourceField": found_field,
            "span": nfkc_clean(found_raw) if not isinstance(found_raw, list) else "、".join(nfkc_clean(x) for x in found_raw),
            "locked": should_lock,
            "isCoarse": coarse_flag,
        }

    # Pass 2 on structured candidates: strip parent prefix (e.g. scoped child entity)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if not pcfg.get("stripParentAttrPrefix") or code not in candidates:
            continue
        cand = candidates[code]
        if not isinstance(cand.get("value"), str):
            continue
        parent_vals: list[str] = []
        for sc in attr.get("scopeAttrCodes") or []:
            pc = candidates.get(str(sc))
            if pc and isinstance(pc.get("value"), str):
                parent_vals.append(pc["value"])
                if pc.get("span"):
                    parent_vals.append(str(pc["span"]))
        if parent_vals:
            re_parsed = _parse_slot_value(attr, cand["value"], compiled, span=cand.get("span", ""), parent_values=parent_vals)
            if re_parsed["status"] == "ok" and re_parsed.get("value"):
                cand["value"] = re_parsed["value"]
                cand["values"] = re_parsed["values"]

    # Also track structured fields whose raw value was explicitly rejected as noise/placeholder
    rejected_struct_fields: set[str] = set()
    if isinstance(raw_item, dict):
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            if code in candidates:
                continue
            pcfg = attr.get("parseConfig") or {}
            hint_fields = list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
            for hf in hint_fields:
                fk = str(hf).strip()
                if not fk or fk not in raw_item or fk in (contracts.get("descriptiveTextFields") or []):
                    continue
                rv = raw_item.get(fk)
                if rv is None or nfkc_clean(rv) == "":
                    continue
                if is_unknown_value(
                    rv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                    attr_parse_cfg=pcfg,
                ) or is_explicit_other(rv, compiled.explicit_other_tokens):
                    rejected_struct_fields.add(fk)
                    continue
                chk = _parse_slot_value(attr, rv, compiled, span=nfkc_clean(rv))
                if chk["status"] != "ok" and str(chk.get("warning") or "").startswith(("rejected_exact", "rejected_pattern")):
                    rejected_struct_fields.add(fk)

    return candidates, consumed_fields, rejected_struct_fields


def _has_unconsumed_text(
    field_texts: dict[str, str],
    candidates: dict[str, dict[str, Any]],
    consumed_fields: set[str],
    rejected_struct_fields: set[str],
    branch: CompiledBranch,
    binding: dict[str, Any] | None,
    route_attr_hints: list[str],
) -> bool:
    """Return True if meaningful unconsumed descriptive or labeled text remains for 9B extraction."""
    contracts = (binding or {}).get("fieldContracts") or {}
    desc_fields = set(contracts.get("descriptiveTextFields") or [])
    skip_fields = set(consumed_fields) | set(rejected_struct_fields) | set(route_attr_hints)
    nested_parents = set(contracts.get("nestedMapFields") or []) | set(contracts.get("labeledTextFields") or [])

    explained_tokens: list[str] = []
    for code, cand in candidates.items():
        if isinstance(cand.get("value"), str) and cand["value"]:
            explained_tokens.append(cand["value"])
        if isinstance(cand.get("span"), str) and cand["span"]:
            explained_tokens.append(cand["span"])
            for part in re.split(r"[\s/|｜,，、;；]+", cand["span"]):
                if len(normalize_loose(part)) >= 2:
                    explained_tokens.append(part)
        attr = branch.effective_attrs_by_code.get(code)
        if attr:
            for sfx in (attr.get("parseConfig") or {}).get("stripSuffixes") or []:
                if len(normalize_loose(str(sfx))) >= 2:
                    explained_tokens.append(str(sfx))
    explained_norms = sorted(
        {normalize_loose(t) for t in explained_tokens if len(normalize_loose(t)) >= 2},
        key=len,
        reverse=True,
    )

    for fk, fv in field_texts.items():
        if not fv or fk in skip_fields:
            continue
        if fk in nested_parents and any(k.startswith(f"{fk}.") for k in field_texts):
            continue
        # Skip raw labeled text field if its sibling nested map field already supplied all KV children
        if fk in (contracts.get("labeledTextFields") or []):
            rem_l = normalize_loose(fv)
            for tok in explained_norms:
                if tok and tok in rem_l:
                    rem_l = rem_l.replace(tok, "")
            # Also strip nested key names that were already consumed
            for cf in consumed_fields:
                if "." in cf:
                    leaf_k = normalize_loose(cf.rsplit(".", 1)[-1])
                    if leaf_k and leaf_k in rem_l:
                        rem_l = rem_l.replace(leaf_k, "")
            if len(rem_l) < 2:
                continue
        if fk not in desc_fields and "." in fk:
            return True
        rem = normalize_loose(fv)
        for tok in explained_norms:
            if tok and tok in rem:
                rem = rem.replace(tok, "")
        if len(rem) >= 2:
            return True
    return False


def build_v4_text_extract_prompt_and_schema(
    branch: CompiledBranch,
    requested_attrs: list[dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Compile and cache deterministic system prompt and strict JSON schema for 9B pure-text joint extraction."""
    cache_key = tuple(str(a["code"]) for a in requested_attrs)
    cached = branch.prompt_cache.get(cache_key)
    if cached is not None:
        return cached

    slot_lines: list[str] = []
    props: dict[str, Any] = {}
    req_codes: list[str] = []

    for attr in requested_attrs:
        code = str(attr["code"])
        label = nfkc_clean(attr.get("label") or code)
        vtype = str(attr.get("valueType") or "text").strip().lower()
        multi = bool(attr.get("multiValue"))
        desc = nfkc_clean(attr.get("description") or "")
        hint = nfkc_clean(attr.get("extractionHint") or "")

        meta_bits = [f"valueType={vtype}"]
        if multi:
            meta_bits.append("multi=true (output list in `values`)")
        if desc:
            meta_bits.append(f"desc={desc}")
        if hint:
            meta_bits.append(f"rule={hint}")
        slot_lines.append(f"- `{code}` ({label}): " + " | ".join(meta_bits))

        req_codes.append(code)
        if multi:
            props[code] = {
                "type": "object",
                "properties": {
                    "source_field": {"type": "string"},
                    "span": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["source_field", "span", "values"],
                "additionalProperties": False,
            }
        else:
            props[code] = {
                "type": "object",
                "properties": {
                    "source_field": {"type": "string"},
                    "span": {"type": "string"},
                    "value": {"type": ["string", "null"]},
                },
                "required": ["source_field", "span", "value"],
                "additionalProperties": False,
            }

    sys_prompt = (
        "You are a precision e-commerce structured text attribute extraction engine.\n"
        "Extract ONLY attributes explicitly supported by ANY provided listing field (including `[title]`, `[sku_name]`, or nested fields) describing the PRIMARY offered product.\n"
        "STRICT RULES:\n"
        "1. Every requested slot key MUST appear in the returned JSON object.\n"
        "2. For every non-null extracted value, you MUST provide `source_field` (exact field name inside square brackets from the listing, without brackets) "
        "and `span` (exact verbatim substring copied from THAT field).\n"
        "3. If a slot is NOT mentioned or only has a null/unknown placeholder, output `{\"source_field\": \"\", \"span\": \"\", \"value\": null}` "
        "(or `\"values\": []` for multi=true).\n"
        "4. NEVER guess, infer from brand/model alone, invent missing units, or stitch quotes across different fields.\n"
        "5. Ignore gift/packaging/bonus/compatibility clauses that do not describe the primary offered product.\n"
        "6. When a structured field gives a coarse term while the title/description gives a more specific grade, purity, or subtype, extract the MORE SPECIFIC verbatim term and cite its exact `source_field` and `span`.\n"
        "7. Keep exact original units for measurements and exact original alphanumeric codes for identifiers.\n\n"
        "Target attribute slots:\n"
        + "\n".join(slot_lines)
        + "\n\nReturn strict JSON matching the schema with no extra keys or text."
    )

    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "v4_text_joint_extraction",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": props,
                "required": req_codes,
                "additionalProperties": False,
            },
        },
    }
    branch.prompt_cache[cache_key] = (sys_prompt, schema)
    return sys_prompt, schema


def _value_consistent_with_span(
    val: str,
    span: str,
    attr: dict[str, Any],
    compiled: CompiledV4Profile,
    *,
    is_numeric_or_pattern: bool = False,
) -> bool:
    """Verify `value` is faithfully derived from `span` via direct match, declared rules, or vocab."""
    if is_numeric_or_pattern:
        return True
    loose_val = normalize_loose(val)
    loose_span = normalize_loose(span)
    if not loose_val or not loose_span:
        return False
    if loose_val in loose_span or loose_span in loose_val:
        return True
    # Check declared valueMap
    pcfg = attr.get("parseConfig") or {}
    val_map = pcfg.get("valueMap") or {}
    if isinstance(val_map, dict):
        norm_val_k = normalize_alias_key(val)
        for mk, mv in val_map.items():
            if normalize_alias_key(str(mv)) == norm_val_k and normalize_loose(str(mk)) in loose_span:
                return True
    # Check negative evidence tokens
    allowed_neg = {normalize_alias_key(str(x)) for x in (pcfg.get("allowNegativeValues") or []) if str(x).strip()}
    if normalize_alias_key(val) in allowed_neg:
        for nt in pcfg.get("negativeEvidenceTokens") or []:
            if normalize_loose(str(nt)) in loose_span:
                return True
    # Check approved vocabulary equivalence for this attribute
    vocab_bucket = compiled.vocab_by_attr_scope.get((str(attr["code"]), "")) or {}
    if vocab_bucket:
        v_ent = vocab_bucket.get(normalize_alias_key(val))
        s_ent = vocab_bucket.get(normalize_alias_key(span))
        if v_ent is not None and s_ent is not None and v_ent.group_code == s_ent.group_code:
            return True
        # Also allow when any alias belonging to v_ent's group appears inside span
        if v_ent is not None:
            for norm_a, ent in vocab_bucket.items():
                if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_span:
                    return True
    # Check coarseCategoryRules mapping (e.g. purity span -> coarse category value)
    derived = derive_coarse_category(span, pcfg)
    if derived and normalize_alias_key(derived) == normalize_alias_key(val):
        return True
    # Allow token overlap >= 50% when value is concise normalized wording of span
    val_chars = set(loose_val)
    span_chars = set(loose_span)
    if val_chars and (len(val_chars & span_chars) / len(val_chars)) >= 0.6:
        return True
    return False


async def extract_branch_attributes_v4(
    *,
    compiled: CompiledV4Profile,
    branch: CompiledBranch,
    record: dict[str, Any],
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    binding: dict[str, Any] | None,
    model_client: ModelClient,
    sem_primary: asyncio.Semaphore | None = None,
) -> dict[str, Any]:
    """Run V4 structured direct read + optional single 9B pure-text joint extraction + CPU audit."""
    if branch.terminal or not branch.effective_attrs:
        return {
            "attributes": {},
            "calls9bText": 0,
            "textSkipped": True,
            "spanStats": {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0, "byAttr": {}},
            "trace": {"terminal": branch.terminal, "structuredLocked": [], "requested9bSlots": []},
        }

    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    candidates, consumed_fields, rejected_struct_fields = _extract_structured_candidates(
        compiled, branch, raw_item, field_texts, nested_kv, binding
    )

    locked_codes = [c for c, v in candidates.items() if v.get("locked")]
    pending_attrs = [
        attr for attr in branch.effective_attrs
        if str(attr["code"]) not in set(locked_codes)
    ]

    route_hints = [str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h)]
    unconsumed = bool(pending_attrs) and _has_unconsumed_text(
        field_texts, candidates, consumed_fields, rejected_struct_fields, branch, binding, route_hints
    )

    span_stats: dict[str, Any] = {
        "checked": 0,
        "directHit": 0,
        "fallbackHit": 0,
        "rejected": 0,
        "byAttr": {},
    }

    def _bump_span(attr_code: str, outcome: str) -> None:
        span_stats["checked"] += 1
        span_stats[outcome] += 1
        b = span_stats["byAttr"].setdefault(attr_code, {"checked": 0, "directHit": 0, "fallbackHit": 0, "rejected": 0})
        b["checked"] += 1
        b[outcome] += 1

    llm_slots: dict[str, Any] = {}
    calls_9b_text = 0
    llm_trace: dict[str, Any] | None = None

    if pending_attrs and unconsumed:
        sys_prompt, schema = build_v4_text_extract_prompt_and_schema(branch, pending_attrs)
        prompt_fields = {k: v for k, v in field_texts.items() if k not in rejected_struct_fields}
        listing_str = format_listing_for_prompt(prompt_fields)
        user_msg = f"Product listing:\n{listing_str}"

        async def _invoke_9b() -> Any:
            return await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=user_msg,
                tier="default",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=1536,
                response_format=schema,
                temperature_override=0.0,
                strict_mode=True,
                required_json_keys=[str(a["code"]) for a in pending_attrs],
            )

        if sem_primary is not None:
            async with sem_primary:
                res = await _invoke_9b()
        else:
            res = await _invoke_9b()

        calls_9b_text = 1
        llm_slots = res.parsedJson
        llm_trace = {
            "model": res.model,
            "latencyMs": res.latencyMs,
            "usage": res.usage,
            "requestedSlots": [str(a["code"]) for a in pending_attrs],
        }

    # Audit & merge structured candidates + 9B extracted slots
    final_attrs: dict[str, dict[str, Any]] = {}
    audit_warnings: list[dict[str, Any]] = []

    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        multi = bool(attr.get("multiValue"))
        vtype = str(attr.get("valueType") or "text").strip().lower()
        measure_kind = str(pcfg.get("measureKind") or "").strip().lower()
        is_num_or_pat = (measure_kind in ("scalar", "multi_axis", "pattern")) or (vtype in ("numeric", "identifier"))

        cand = candidates.get(code)
        if cand is not None and cand.get("locked"):
            final_attrs[code] = {
                "code": code,
                "status": "ok",
                "rawValue": cand["rawValue"],
                "value": cand["value"],
                "values": cand["values"],
                "parsedValue": cand.get("parsedValue"),
                "source": "structured",
                "sourceField": cand.get("sourceField") or "",
                "span": cand.get("span") or "",
            }
            continue

        entry = llm_slots.get(code) if isinstance(llm_slots, dict) else None
        text_accepted: dict[str, Any] | None = None

        if isinstance(entry, dict):
            src_field = nfkc_clean(entry.get("source_field") or "").strip("[] ")
            span = nfkc_clean(entry.get("span") or "")
            if multi:
                raw_vals = entry.get("values") if isinstance(entry.get("values"), list) else []
                parsed_multi = _parse_slot_value(attr, raw_vals, compiled, span=span, source_field=src_field)
                if parsed_multi["status"] == "ok" and parsed_multi["values"]:
                    grounded, matched_field, fb_used, g_reason = verify_span_in_fields(
                        span, src_field, field_texts, allow_fallback=True
                    )
                    if grounded:
                        _bump_span(code, "fallbackHit" if fb_used else "directHit")
                        field_body = field_texts.get(matched_field or "", "")
                        grounded_vals: list[str] = []
                        for item_v in parsed_multi["values"]:
                            ok_item, _, _, _ = verify_span_in_fields(
                                item_v, matched_field or "", {matched_field or "": field_body}, allow_fallback=False
                            )
                            if ok_item or _value_consistent_with_span(item_v, span, attr, compiled):
                                grounded_vals.append(item_v)
                        if grounded_vals:
                            text_accepted = {
                                "code": code,
                                "status": "ok",
                                "rawValue": raw_vals,
                                "value": grounded_vals,
                                "values": grounded_vals,
                                "parsedValue": grounded_vals,
                                "source": "text",
                                "sourceField": matched_field or src_field,
                                "span": span,
                                "spanFallbackField": fb_used,
                            }
                    else:
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": g_reason, "span": span, "sourceField": src_field})
            else:
                raw_val = entry.get("value")
                parsed_single = _parse_slot_value(attr, raw_val, compiled, span=span, source_field=src_field)
                if parsed_single["status"] == "ok" and parsed_single["value"] is not None:
                    grounded, matched_field, fb_used, g_reason = verify_span_in_fields(
                        span, src_field, field_texts, allow_fallback=True
                    )
                    if not grounded:
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": g_reason, "span": span, "sourceField": src_field, "value": raw_val})
                    elif not _value_consistent_with_span(
                        str(parsed_single["value"]),
                        span,
                        attr,
                        compiled,
                        is_numeric_or_pattern=is_num_or_pat,
                    ):
                        _bump_span(code, "rejected")
                        audit_warnings.append({"attr": code, "reason": "value_inconsistent_with_span", "span": span, "value": parsed_single["value"]})
                    else:
                        _bump_span(code, "fallbackHit" if fb_used else "directHit")
                        text_accepted = {
                            "code": code,
                            "status": "ok",
                            "rawValue": raw_val,
                            "value": parsed_single["value"],
                            "values": parsed_single["values"],
                            "parsedValue": parsed_single.get("parsedValue"),
                            "source": "text",
                            "sourceField": matched_field or src_field,
                            "span": span,
                            "spanFallbackField": fb_used,
                        }
                elif parsed_single["status"] == "missing" and raw_val is not None and nfkc_clean(raw_val) != "":
                    if is_num_or_pat and span:
                        grounded, matched_field, fb_used, _ = verify_span_in_fields(
                            span, src_field, field_texts, allow_fallback=True
                        )
                        if grounded:
                            re_span = _parse_slot_value(attr, span, compiled, span=span, source_field=matched_field or src_field)
                            if re_span["status"] == "ok" and re_span["value"] is not None:
                                _bump_span(code, "fallbackHit" if fb_used else "directHit")
                                text_accepted = {
                                    "code": code,
                                    "status": "ok",
                                    "rawValue": span,
                                    "value": re_span["value"],
                                    "values": re_span["values"],
                                    "parsedValue": re_span.get("parsedValue"),
                                    "source": "text",
                                    "sourceField": matched_field or src_field,
                                    "span": span,
                                    "spanFallbackField": fb_used,
                                }
                            else:
                                audit_warnings.append({"attr": code, "reason": parsed_single.get("warning"), "value": raw_val, "span": span})
                        else:
                            _bump_span(code, "rejected")
                            audit_warnings.append({"attr": code, "reason": "ungrounded_and_invalid", "value": raw_val, "span": span})
                    else:
                        audit_warnings.append({"attr": code, "reason": parsed_single.get("warning"), "value": raw_val})

        # Merge refinable structured candidate with text extraction result
        if cand is not None and text_accepted is not None:
            s_val = str(cand["value"])
            t_val = str(text_accepted["value"])
            rel = check_refinement_relation(s_val, t_val, pcfg)
            if rel in ("refines", "same"):
                text_accepted["refinedFromStructured"] = s_val if rel == "refines" else None
                final_attrs[code] = text_accepted
            else:
                # Preserve structured value when text value is not a refinement of the coarse structured value
                audit_warnings.append(
                    {
                        "attr": code,
                        "reason": "structured_text_conflict_kept_structured",
                        "structuredValue": s_val,
                        "textValue": t_val,
                    }
                )
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": cand["rawValue"],
                    "value": cand["value"],
                    "values": cand["values"],
                    "parsedValue": cand.get("parsedValue"),
                    "source": "structured",
                    "sourceField": cand.get("sourceField") or "",
                    "span": cand.get("span") or "",
                    "conflictingTextValue": t_val,
                }
        elif text_accepted is not None:
            final_attrs[code] = text_accepted
        elif cand is not None:
            final_attrs[code] = {
                "code": code,
                "status": "ok",
                "rawValue": cand["rawValue"],
                "value": cand["value"],
                "values": cand["values"],
                "parsedValue": cand.get("parsedValue"),
                "source": "structured",
                "sourceField": cand.get("sourceField") or "",
                "span": cand.get("span") or "",
            }
        else:
            final_attrs[code] = {
                "code": code,
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "parsedValue": None,
                "source": "none",
                "sourceField": "",
                "span": "",
            }

    # Post-pass 1: strip parent attribute prefix (e.g. scoped child entity)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        if not pcfg.get("stripParentAttrPrefix"):
            continue
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok" or not isinstance(slot.get("value"), str):
            continue
        parent_vals: list[str] = []
        for sc in attr.get("scopeAttrCodes") or []:
            ps = final_attrs.get(str(sc))
            if ps and ps.get("status") == "ok" and isinstance(ps.get("value"), str):
                parent_vals.append(ps["value"])
                if ps.get("span"):
                    parent_vals.append(str(ps["span"]))
        if parent_vals:
            re_clean = apply_text_cleaners(
                slot["value"],
                pcfg,
                parent_values=parent_vals,
                span=slot.get("span", ""),
                source_field=str(slot.get("sourceField") or ""),
            )
            if re_clean["status"] == "ok" and re_clean.get("value"):
                slot["value"] = re_clean["value"]
                slot["values"] = [re_clean["value"]]

    # Post-pass 2: deterministic attribute derivation & coarse-category mapping (e.g. purity -> coarse material)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        deriv_src = str(pcfg.get("deriveFromAttr") or "").strip()
        coarse_rules = pcfg.get("coarseCategoryRules") or []
        if not deriv_src and not coarse_rules:
            continue

        cur_slot = final_attrs.get(code)
        # First try deterministic derivation from `deriveFromAttr` when present and populated
        if deriv_src:
            src_slot = final_attrs.get(deriv_src)
            if src_slot and src_slot.get("status") == "ok" and isinstance(src_slot.get("value"), str):
                derived_cat = derive_coarse_category(src_slot["value"], pcfg)
                if derived_cat:
                    final_attrs[code] = {
                        "code": code,
                        "status": "ok",
                        "rawValue": src_slot["value"],
                        "value": derived_cat,
                        "values": [derived_cat],
                        "parsedValue": {"derivedFrom": deriv_src, "sourceValue": src_slot["value"], "category": derived_cat},
                        "source": "derived",
                        "sourceField": src_slot.get("sourceField") or "",
                        "span": src_slot.get("span") or "",
                    }
                    continue

        # Otherwise, if this attribute itself has a value and declares coarseCategoryRules, normalize to its coarse category
        if coarse_rules and cur_slot and cur_slot.get("status") == "ok" and isinstance(cur_slot.get("value"), str):
            mapped_cat = derive_coarse_category(cur_slot["value"], pcfg)
            if mapped_cat:
                cur_slot["rawValue"] = cur_slot.get("rawValue") or cur_slot["value"]
                cur_slot["value"] = mapped_cat
                cur_slot["values"] = [mapped_cat]
                cur_slot["parsedValue"] = {"category": mapped_cat, "sourceValue": cur_slot["rawValue"]}

    return {
        "attributes": final_attrs,
        "calls9bText": calls_9b_text,
        "textSkipped": calls_9b_text == 0,
        "spanStats": span_stats,
        "trace": {
            "terminal": False,
            "structuredLocked": locked_codes,
            "structuredCandidates": sorted(candidates.keys()),
            "unconsumedText": unconsumed,
            "llm9b": llm_trace,
            "auditWarnings": audit_warnings,
        },
    }
