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
    extract_narrative_terms_from_text,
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
    text_has_declared_unit,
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
        res = parse_pattern_value(
            raw_val,
            pcfg,
            span=span,
            source_field=source_field,
            from_structured=from_structured,
        )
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

    res = apply_text_cleaners(
        raw_val,
        pcfg,
        parent_values=parent_values,
        span=span,
        source_field=source_field,
        unknown_sentinels=compiled.unknown_sentinels,
    )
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
        # Determine lock vs refinable/merge purely from config (`coarseValues` keeps coarse terms open for text refinement;
        # `structuredMode == "merge"` keeps multi-value slots open so text cues can merge into structured items).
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
    # If stripping the parent prefix leaves a sentinel/rejected token, drop the candidate cleanly!
    rejected_struct_fields: set[str] = set()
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
            re_parsed = _parse_slot_value(
                attr,
                cand["value"],
                compiled,
                span=cand.get("span", ""),
                source_field=str(cand.get("sourceField") or ""),
                parent_values=parent_vals,
                from_structured=True,
            )
            if re_parsed["status"] == "ok" and re_parsed.get("value"):
                cand["value"] = re_parsed["value"]
                cand["values"] = re_parsed["values"]
            else:
                src_fk = str(cand.get("sourceField") or "")
                candidates.pop(code, None)
                if src_fk:
                    consumed_fields.discard(src_fk)
                    rejected_struct_fields.add(src_fk)

    # Also track structured fields whose raw value was rejected as noise/placeholder across ALL referencing attributes
    field_ref_counts: dict[str, int] = {}
    field_reject_counts: dict[str, int] = {}
    desc_field_set = set(contracts.get("descriptiveTextFields") or [])
    if isinstance(raw_item, dict):
        for attr in branch.effective_attrs:
            code = str(attr["code"])
            pcfg = attr.get("parseConfig") or {}
            hint_fields = list(pcfg.get("preferFieldOrder") or attr.get("sourceFieldHints") or [])
            for hf in hint_fields:
                fk = str(hf).strip()
                if not fk or fk not in raw_item or fk in desc_field_set:
                    continue
                field_ref_counts[fk] = field_ref_counts.get(fk, 0) + 1
                if code in candidates and candidates[code].get("sourceField") == fk:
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
                    field_reject_counts[fk] = field_reject_counts.get(fk, 0) + 1
                    continue
                chk = _parse_slot_value(attr, rv, compiled, span=nfkc_clean(rv), source_field=fk, from_structured=True)
                if chk["status"] != "ok":
                    field_reject_counts[fk] = field_reject_counts.get(fk, 0) + 1
        for fk, rcnt in field_reject_counts.items():
            if rcnt >= field_ref_counts.get(fk, 1) and fk not in consumed_fields:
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
        val_str = cand["value"] if isinstance(cand.get("value"), str) else ""
        span_str = cand["span"] if isinstance(cand.get("span"), str) else ""
        if val_str:
            explained_tokens.append(val_str)
        attr = branch.effective_attrs_by_code.get(code)
        pcfg = (attr.get("parseConfig") or {}) if attr else {}
        # Include raw span tokens when bilingual splitting was applied (e.g. BrandEN/BrandCN) or span wasn't suffix-stripped;
        # avoid erasing stripped trailing category/style suffixes from descriptive text so style slots can still read them!
        if span_str and (
            pcfg.get("preferBilingualChinese")
            or (val_str and normalize_loose(val_str) == normalize_loose(span_str))
        ):
            explained_tokens.append(span_str)
            for part in re.split(r"[\s/|｜,，、;；]+", span_str):
                if len(normalize_loose(part)) >= 2:
                    explained_tokens.append(part)
        if attr and pcfg.get("preferBilingualChinese"):
            for sfx in pcfg.get("stripSuffixes") or []:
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
        "6. When a structured field gives a coarse term while the title/description gives a more specific grade, purity, process, inlay, or subtype, extract the MORE SPECIFIC verbatim term and cite its exact `source_field` and `span`.\n"
        "7. Keep exact original units for measurements (NEVER invent a unit for a bare number!) and preserve ALL contiguous and space-separated valid code segments for `valueType=identifier` (NEVER truncate trailing code segments, and NEVER copy brand/series/style names or name+size phrases into identifier slots).\n"
        "8. For specific-granularity spec slots, preserve ALL modifiers/qualifiers/settings verbatim without generalizing to a hypernym. For coarse-granularity slots whose `rule=` lists standard classes, output the exact matching standard class name while citing the exact verbatim `span` from the listing.\n\n"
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
    pcfg = attr.get("parseConfig") or {}
    vtype = str(attr.get("valueType") or "text").strip().lower()
    measure_kind = str(pcfg.get("measureKind") or "").strip().lower()

    if is_numeric_or_pattern:
        # Strict numeric unit provenance: never allow 9B to fabricate units for unitless bare numbers!
        if measure_kind in ("scalar", "multi_axis") or vtype == "numeric":
            if pcfg.get("requireUnit", True) and not text_has_declared_unit(span, pcfg):
                return False
            # Ensure the numbers parsed from span exist (prevents citing an unrelated span)
            span_digits = re.findall(r"\d+(?:\.\d+)?", nfkc_clean(span))
            if not span_digits:
                return False
            return True
        # Pattern & identifier slots must actually appear in span (or map via valueMap)
        loose_val = normalize_loose(val)
        loose_span = normalize_loose(span)
        if not loose_val or not loose_span:
            return False
        if loose_val in loose_span or loose_span in loose_val:
            return True
        val_map = pcfg.get("valueMap") or {}
        if isinstance(val_map, dict):
            norm_val_k = normalize_alias_key(val)
            for mk, mv in val_map.items():
                if normalize_alias_key(str(mv)) == norm_val_k and normalize_loose(str(mk)) in loose_span:
                    return True
        return False

    loose_val = normalize_loose(val)
    loose_span = normalize_loose(span)
    if not loose_val or not loose_span:
        return False

    granularity = str((attr.get("groupingConfig") or {}).get("granularity") or "").strip().lower()
    canon_coarse = bool(pcfg.get("canonicalizeToCoarse"))

    # For specific/composite granularity slots, prevent hallucinating extra specificity not present in `span`
    # (e.g. turning a 1-char coarse span into a longer specific subtype not in `span`).
    if granularity in ("specific", "composite"):
        if loose_val in loose_span:
            return True
    else:
        if loose_val in loose_span or loose_span in loose_val:
            return True
    # Check declared valueMap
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
    # Check narrativeTermRules / titleCueRules (allows cleaned canonical atomic terms backed by narrative span)
    for rkey in ("narrativeTermRules", "titleCueRules"):
        nrules = pcfg.get(rkey) or []
        if nrules:
            extracted_from_span = extract_narrative_terms_from_text(span, nrules)
            if any(normalize_alias_key(x) == normalize_alias_key(val) for x in extracted_from_span):
                return True
    # Check approved vocabulary equivalence for this attribute
    vocab_bucket = compiled.vocab_by_attr_scope.get((str(attr["code"]), "")) or {}
    if vocab_bucket:
        v_ent = vocab_bucket.get(normalize_alias_key(val))
        s_ent = vocab_bucket.get(normalize_alias_key(span))
        if v_ent is not None and s_ent is not None and v_ent.group_code == s_ent.group_code:
            return True
        if canon_coarse and s_ent is not None:
            # Span itself is a valid approved vocab term; post-pass will canonicalize from span
            return True
        # Also allow when any alias belonging to v_ent's group appears inside span
        if v_ent is not None:
            for norm_a, ent in vocab_bucket.items():
                if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_span:
                    return True
    # Check coarseCategoryRules mapping (e.g. purity span -> coarse category value, or subtype -> standard class)
    derived = derive_coarse_category(span, pcfg)
    if derived:
        if normalize_alias_key(derived) == normalize_alias_key(val):
            return True
        if canon_coarse:
            # Span itself deterministically maps to a declared coarse class; post-pass will canonicalize from span
            return True
    # Disallow fuzzy char-overlap fallback on coarse/enum or strict specific attributes
    if canon_coarse or granularity in ("specific", "composite"):
        return False
    # Allow token overlap >= 60% when value is concise normalized wording of span
    val_chars = set(loose_val)
    span_chars = set(loose_span)
    if val_chars and (len(val_chars & span_chars) / len(val_chars)) >= 0.6:
        return True
    return False


def _extend_unbroken_identifier_in_field(
    code_val: str,
    field_text: str,
    parse_cfg: dict[str, Any] | None = None,
) -> str:
    """Restore truncated mid-token segments (and optional space-separated trailing code segments) from `field_text`."""
    if not code_val or not field_text:
        return code_val
    clean_ft = nfkc_clean(field_text)
    out = code_val
    if " " not in out:
        m = re.search(rf"(?<![A-Za-z0-9]){re.escape(out)}((?:[-_./][A-Za-z0-9]+)+)(?![A-Za-z0-9])", clean_ft, flags=re.IGNORECASE)
        if m:
            out = f"{out}{m.group(1)}"

    pcfg = parse_cfg or {}
    if pcfg.get("extendSpaceCodeSegments"):
        seg_pat = str(pcfg.get("spaceSegmentPattern") or r"^[A-Z0-9]{2,6}$")
        req_digit = bool(pcfg.get("spaceSegmentRequireDigit", True))
        max_extra = int(pcfg.get("spaceSegmentMaxExtra") or 2)
        reject_pats = [str(p) for p in (pcfg.get("spaceSegmentRejectPatterns") or []) if str(p).strip()]
        trailing_toks = {str(t).strip().casefold() for t in (pcfg.get("stripTrailingTokens") or []) if str(t).strip()}

        # Locate `out` in `clean_ft` and inspect immediately following space-separated tokens
        m_pos = re.search(rf"(?<![A-Za-z0-9]){re.escape(out)}(?![A-Za-z0-9])", clean_ft, flags=re.IGNORECASE)
        if m_pos:
            tail = clean_ft[m_pos.end():]
            added = 0
            cur_tail = tail
            while added < max_extra:
                m_next = re.match(r"^\s+([A-Za-z0-9]+)(?=$|\s|[^A-Za-z0-9])", cur_tail)
                if not m_next:
                    break
                tok = m_next.group(1)
                after_tok = cur_tail[m_next.end():]
                # Skip if followed immediately by decimal/dimension/unit punctuation or lowercase alpha
                if after_tok and after_tok[0] in ".*×x/":
                    break
                if tok.casefold() in trailing_toks:
                    break
                if not re.fullmatch(seg_pat, tok):
                    break
                if req_digit and not re.search(r"\d", tok):
                    break
                if any(re.search(rp, tok, flags=re.IGNORECASE) for rp in reject_pats):
                    break
                out = f"{out} {tok}"
                cur_tail = after_tok
                added += 1
    return out


def _extend_attached_modifier_in_field(
    val_str: str,
    span_str: str,
    field_text: str,
    parse_cfg: dict[str, Any],
) -> tuple[str, str]:
    """If a text-extracted spec value is immediately followed in `field_text` by a declared attached modifier, include it."""
    mods = [str(m).strip() for m in (parse_cfg.get("extendAttachedModifiers") or []) if str(m).strip()]
    if not mods or not val_str or not span_str or not field_text:
        return val_str, span_str
    clean_ft = nfkc_clean(field_text)
    stop_follows = [str(sf).strip() for sf in (parse_cfg.get("extendStopFollows") or []) if str(sf).strip()]
    cur_val = val_str
    cur_span = span_str
    for mod in sorted(mods, key=len, reverse=True):
        if mod.casefold() in cur_val.casefold():
            continue
        pat = re.escape(cur_span) + re.escape(mod)
        m = re.search(pat, clean_ft, flags=re.IGNORECASE)
        if not m:
            continue
        after = clean_ft[m.end():].lstrip()
        if stop_follows and any(after.startswith(sf) for sf in stop_follows):
            continue
        cur_span = clean_ft[m.start():m.end()]
        if cur_val.casefold() == span_str.casefold():
            cur_val = f"{cur_val}{mod}"
        else:
            cur_val = f"{cur_val}{mod}"
        break
    return cur_val, cur_span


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
                        final_single_val = parsed_single["value"]
                        final_single_vals = parsed_single["values"]
                        final_single_parsed = parsed_single.get("parsedValue")
                        if vtype == "identifier" and pcfg.get("extendUnbrokenTokenInField") and isinstance(final_single_val, str):
                            extended = _extend_unbroken_identifier_in_field(
                                final_single_val,
                                field_texts.get(matched_field or src_field, ""),
                                pcfg,
                            )
                            if extended != final_single_val:
                                re_ext = parse_identifier_value(extended, pcfg, from_structured=False)
                                if re_ext["status"] == "ok" and re_ext.get("value"):
                                    final_single_val = re_ext["value"]
                                    final_single_vals = [re_ext["value"]]
                                    final_single_parsed = re_ext.get("parsedValue")
                        final_span = span
                        if pcfg.get("extendAttachedModifiers") and isinstance(final_single_val, str):
                            ext_v, ext_s = _extend_attached_modifier_in_field(
                                final_single_val,
                                final_span,
                                field_texts.get(matched_field or src_field, ""),
                                pcfg,
                            )
                            if ext_v != final_single_val:
                                final_single_val = ext_v
                                final_single_vals = [ext_v]
                                final_single_parsed = ext_v
                                final_span = ext_s
                        text_accepted = {
                            "code": code,
                            "status": "ok",
                            "rawValue": raw_val,
                            "value": final_single_val,
                            "values": final_single_vals,
                            "parsedValue": final_single_parsed,
                            "source": "text",
                            "sourceField": matched_field or src_field,
                            "span": final_span,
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

        # Merge structured candidate with text extraction result
        if cand is not None and text_accepted is not None:
            if multi:
                merged_vals: list[str] = []
                seen_mv: set[str] = set()
                for mv in [*(cand.get("values") or []), *(text_accepted.get("values") or [])]:
                    mk = normalize_alias_key(str(mv), strip_punctuation=True)
                    if mk and mk not in seen_mv:
                        seen_mv.add(mk)
                        merged_vals.append(str(mv))
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": cand["rawValue"],
                    "value": merged_vals,
                    "values": merged_vals,
                    "parsedValue": merged_vals,
                    "source": "structured+text",
                    "sourceField": cand.get("sourceField") or text_accepted.get("sourceField") or "",
                    "span": cand.get("span") or text_accepted.get("span") or "",
                }
            else:
                s_val = str(cand["value"])
                t_val = str(text_accepted["value"])
                # Guard against hallucinated refinement citing the exact same structured field/span with no new text evidence
                same_unrefined_span = (
                    str(text_accepted.get("sourceField") or "") == str(cand.get("sourceField") or "")
                    and normalize_loose(str(text_accepted.get("span") or "")) == normalize_loose(s_val)
                    and normalize_loose(t_val) != normalize_loose(s_val)
                )
                rel = "conflict" if same_unrefined_span else check_refinement_relation(s_val, t_val, pcfg)
                if rel == "refines":
                    text_accepted["refinedFromStructured"] = s_val
                    final_attrs[code] = text_accepted
                elif rel == "same":
                    # Keep clean structured value (avoids replacing base value with adjectival variant)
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

        # Deterministic multi-value cue extraction from declared text/title fields (e.g. explicit title/series feature names)
        if multi and pcfg.get("titleCueRules") and pcfg.get("cueExtractFromFields"):
            cue_hits: list[str] = []
            cue_field = ""
            cue_span = ""
            for cf in pcfg.get("cueExtractFromFields") or []:
                ftxt = field_texts.get(str(cf), "")
                if not ftxt:
                    continue
                found_cues = extract_narrative_terms_from_text(ftxt, pcfg["titleCueRules"])
                if found_cues:
                    if not cue_field:
                        cue_field = str(cf)
                        cue_span = ftxt
                    for fc in found_cues:
                        if fc not in cue_hits:
                            cue_hits.append(fc)
            if cue_hits:
                cur = final_attrs[code]
                existing = list(cur.get("values") or []) if cur.get("status") == "ok" else []
                merged_cues: list[str] = []
                seen_ck: set[str] = set()
                for mv in [*existing, *cue_hits]:
                    ck = normalize_alias_key(str(mv), strip_punctuation=True)
                    if ck and ck not in seen_ck:
                        seen_ck.add(ck)
                        merged_cues.append(str(mv))
                if merged_cues:
                    if cur.get("status") == "ok":
                        cur["value"] = merged_cues
                        cur["values"] = merged_cues
                        cur["parsedValue"] = merged_cues
                    else:
                        final_attrs[code] = {
                            "code": code,
                            "status": "ok",
                            "rawValue": cue_hits,
                            "value": merged_cues,
                            "values": merged_cues,
                            "parsedValue": merged_cues,
                            "source": "text",
                            "sourceField": cue_field,
                            "span": cue_span,
                        }

    # Post-pass 1: strip parent attribute prefix (e.g. scoped child entity); drop slot if result becomes unknown/rejected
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
            sc_code = str(sc)
            ps = final_attrs.get(sc_code)
            if ps and ps.get("status") == "ok" and isinstance(ps.get("value"), str):
                parent_vals.append(ps["value"])
                if ps.get("span"):
                    parent_vals.append(str(ps["span"]))
                # Include approved vocab aliases belonging to the parent's group (e.g. short brand alias prefix)
                p_vocab = compiled.vocab_by_attr_scope.get((sc_code, "")) or {}
                p_ent = p_vocab.get(normalize_alias_key(ps["value"]))
                if p_ent is not None:
                    for ent in p_vocab.values():
                        if ent.group_code == p_ent.group_code and ent.raw_alias:
                            parent_vals.append(ent.raw_alias)
        if parent_vals:
            re_clean = apply_text_cleaners(
                slot["value"],
                pcfg,
                parent_values=parent_vals,
                span=slot.get("span", ""),
                source_field=str(slot.get("sourceField") or ""),
                unknown_sentinels=compiled.unknown_sentinels,
            )
            if re_clean["status"] == "ok" and re_clean.get("value") and not is_unknown_value(
                re_clean["value"],
                unknown_sentinels=compiled.unknown_sentinels,
                default_negative_sentinels=compiled.default_negative_sentinels,
                attr_parse_cfg=pcfg,
            ):
                slot["value"] = re_clean["value"]
                slot["values"] = [re_clean["value"]]
            else:
                audit_warnings.append({"attr": code, "reason": "invalid_after_parent_prefix_strip", "value": slot["value"]})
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

    # Post-pass 1.5: cross-attribute collision guard (e.g. prevent text-extracted identifier from duplicating series/brand or series+size)
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        slot = final_attrs.get(code)
        if not slot or slot.get("status") != "ok" or not isinstance(slot.get("value"), str):
            continue
        if slot.get("source") != "text":
            continue
        val_norm = normalize_loose(slot["value"])
        if not val_norm:
            continue
        dropped = False
        for ref_code in pcfg.get("rejectMatchesAttr") or []:
            other = final_attrs.get(str(ref_code))
            if not other or other.get("status") != "ok" or not isinstance(other.get("value"), str):
                continue
            other_norms = {normalize_loose(other["value"])}
            if other.get("span"):
                other_norms.add(normalize_loose(str(other["span"])))
            other_norms.discard("")
            if val_norm in other_norms:
                dropped = True
                break
        if not dropped:
            for ref_code in pcfg.get("rejectAttrPlusShortNum") or []:
                other = final_attrs.get(str(ref_code))
                if not other or other.get("status") != "ok" or not isinstance(other.get("value"), str):
                    continue
                on = normalize_loose(other["value"])
                if len(on) >= 2 and (
                    re.fullmatch(rf"{re.escape(on)}\d{{1,2}}", val_norm)
                    or re.fullmatch(rf"\d{{1,2}}{re.escape(on)}", val_norm)
                ):
                    dropped = True
                    break
        if dropped:
            audit_warnings.append({"attr": code, "reason": "cross_attr_collision_rejected", "value": slot["value"]})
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

    # Post-pass 2: deterministic attribute derivation & coarse-category canonicalization
    all_listing_text = " ".join(field_texts.values())
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        deriv_src = str(pcfg.get("deriveFromAttr") or "").strip()
        deriv_if_missing_src = str(pcfg.get("deriveIfMissingFromAttr") or "").strip()
        coarse_rules = pcfg.get("coarseCategoryRules") or []
        canon_coarse = bool(pcfg.get("canonicalizeToCoarse"))
        if not deriv_src and not deriv_if_missing_src and not coarse_rules and not canon_coarse:
            continue

        cur_slot = final_attrs.get(code)
        # 1. Deterministic derivation from `deriveFromAttr` when present and populated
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

        # 2. Optional fallback derivation when current slot is missing and no blocking context patterns appear
        if deriv_if_missing_src and (not cur_slot or cur_slot.get("status") != "ok"):
            src_slot = final_attrs.get(deriv_if_missing_src)
            if src_slot and src_slot.get("status") == "ok" and isinstance(src_slot.get("value"), str):
                block_pats = pcfg.get("deriveIfMissingBlockPatterns") or []
                blocked = any(re.search(str(bp), all_listing_text, flags=re.IGNORECASE) for bp in block_pats if bp)
                if not blocked:
                    d_rules = pcfg.get("deriveIfMissingRules") or []
                    derived_fb = derive_coarse_category(src_slot["value"], {"coarseCategoryRules": d_rules})
                    if derived_fb:
                        final_attrs[code] = {
                            "code": code,
                            "status": "ok",
                            "rawValue": src_slot["value"],
                            "value": derived_fb,
                            "values": [derived_fb],
                            "parsedValue": {"derivedFrom": deriv_if_missing_src, "sourceValue": src_slot["value"], "category": derived_fb},
                            "source": "derived",
                            "sourceField": src_slot.get("sourceField") or "",
                            "span": src_slot.get("span") or "",
                        }
                        continue

        # 3. Canonicalize coarse taxonomic attributes to approved standard class.
        #    Keep 9B's valid coarse class when `span` genuinely matches that class's rule/vocab;
        #    otherwise override from `span` (fixes cross-class mis-mappings like subtype -> wrong class).
        if cur_slot and cur_slot.get("status") == "ok" and isinstance(cur_slot.get("value"), str):
            mapped_cat: str | None = None
            span_str = str(cur_slot.get("span") or "").strip()
            if canon_coarse:
                vocab_bucket = compiled.vocab_by_attr_scope.get((code, "")) or {}
                v_ent = vocab_bucket.get(normalize_alias_key(cur_slot["value"]))
                val_canon = v_ent.canonical_name if v_ent is not None else None
                if span_str and cur_slot.get("source") == "text":
                    s_ent = vocab_bucket.get(normalize_alias_key(span_str))
                    if s_ent is not None:
                        mapped_cat = s_ent.canonical_name
                    else:
                        span_supports_val = False
                        if val_canon:
                            # Check if compound span contains any pattern of val_canon's coarse rule or any alias in val_canon's vocab group
                            for rule in coarse_rules:
                                if str(rule.get("category") or "").strip() == val_canon:
                                    if any(re.search(str(pat), span_str, flags=re.IGNORECASE) for pat in (rule.get("patterns") or []) if pat):
                                        span_supports_val = True
                                        break
                            if not span_supports_val and v_ent is not None:
                                loose_sp = normalize_loose(span_str)
                                for ent in vocab_bucket.values():
                                    if ent.group_code == v_ent.group_code and normalize_loose(ent.raw_alias) in loose_sp:
                                        span_supports_val = True
                                        break
                        if span_supports_val and val_canon:
                            mapped_cat = val_canon
                        elif coarse_rules:
                            mapped_cat = derive_coarse_category(span_str, pcfg)
                if mapped_cat is None and val_canon is not None:
                    mapped_cat = val_canon
            if mapped_cat is None and coarse_rules:
                mapped_cat = derive_coarse_category(cur_slot["value"], pcfg)
            if mapped_cat:
                cur_slot["rawValue"] = cur_slot.get("rawValue") or cur_slot["value"]
                cur_slot["value"] = mapped_cat
                cur_slot["values"] = [mapped_cat]
                cur_slot["parsedValue"] = {"category": mapped_cat, "sourceValue": cur_slot["rawValue"]}

    # Post-pass 2.5: deterministic CPU coarse->fine refinement scan & config-driven missing-slot fallback scan
    for attr in branch.effective_attrs:
        code = str(attr["code"])
        pcfg = attr.get("parseConfig") or {}
        cur_slot = final_attrs.get(code)

        # (a) Deterministic CPU refinement from declared text fields for coarse structured values
        refine_fields = [str(f) for f in (pcfg.get("cpuRefineFromFields") or []) if str(f)]
        if (
            refine_fields
            and cur_slot
            and cur_slot.get("status") == "ok"
            and cur_slot.get("source") == "structured"
            and isinstance(cur_slot.get("value"), str)
            and is_coarse_value(cur_slot["value"], pcfg)
        ):
            s_norm = normalize_loose(cur_slot["value"])
            families = pcfg.get("refinementFamilies") or {}
            cand_children: list[str] = []
            for fh, chs in families.items():
                if normalize_loose(str(fh)) == s_norm:
                    for ch in chs or []:
                        cs = nfkc_clean(ch)
                        if cs and normalize_loose(cs) != s_norm:
                            cand_children.append(cs)
            if cand_children:
                cand_children = sorted(set(cand_children), key=len, reverse=True)
                matched_ref: tuple[str, str] | None = None
                for rf in refine_fields:
                    ftxt = field_texts.get(rf, "")
                    if not ftxt:
                        continue
                    clean_ft = nfkc_clean(ftxt)
                    for ch in cand_children:
                        m = re.search(re.escape(ch), clean_ft, flags=re.IGNORECASE)
                        if m:
                            chk = _parse_slot_value(attr, ch, compiled, span=m.group(0), source_field=rf)
                            if chk["status"] == "ok" and chk.get("value"):
                                matched_ref = (str(chk["value"]), rf)
                                break
                    if matched_ref:
                        break
                if matched_ref:
                    ref_val, ref_fk = matched_ref
                    cur_slot["refinedFromStructured"] = cur_slot["value"]
                    cur_slot["rawValue"] = ref_val
                    cur_slot["value"] = ref_val
                    cur_slot["values"] = [ref_val]
                    cur_slot["parsedValue"] = ref_val
                    cur_slot["source"] = "text"
                    cur_slot["sourceField"] = ref_fk
                    cur_slot["span"] = ref_val

        # (b) Config-driven deterministic fallback scan when a slot is still MISSING after structured + 9B
        fb_cfg = pcfg.get("fallbackScan")
        if isinstance(fb_cfg, dict) and (not cur_slot or cur_slot.get("status") != "ok"):
            fb_fields = [str(f) for f in (fb_cfg.get("fields") or []) if str(f)]
            fb_mode = str(fb_cfg.get("mode") or "coarse_rules").strip().lower()
            mask_terms = sorted([str(m).strip() for m in (fb_cfg.get("maskTerms") or []) if str(m).strip()], key=len, reverse=True)
            fb_excludes = [str(p) for p in (fb_cfg.get("excludePatterns") or []) if str(p).strip()]

            def _mask_text(txt: str) -> str:
                masked = nfkc_clean(txt)
                for mt in mask_terms:
                    masked = re.sub(re.escape(mt), lambda m: " " * len(m.group(0)), masked, flags=re.IGNORECASE)
                return masked

            found_fb: tuple[str, str, str] | None = None  # (canonical_val, span, field)
            for fk in fb_fields:
                ftxt = field_texts.get(fk, "")
                if not ftxt:
                    continue
                masked = _mask_text(ftxt)
                if fb_mode == "coarse_rules":
                    rules = pcfg.get("coarseCategoryRules") or []
                    for rule in rules:
                        cat = str(rule.get("category") or "").strip()
                        if not cat:
                            continue
                        pats = sorted([str(p) for p in (rule.get("patterns") or []) if str(p).strip()], key=len, reverse=True)
                        for pat in pats:
                            m = re.search(pat, masked, flags=re.IGNORECASE)
                            if not m:
                                continue
                            sp = m.group(0).strip()
                            if not sp:
                                continue
                            if fb_excludes and any(re.search(ep, sp, flags=re.IGNORECASE) for ep in fb_excludes):
                                continue
                            chk = _parse_slot_value(attr, cat, compiled, span=sp, source_field=fk)
                            if chk["status"] == "ok" and chk.get("value"):
                                found_fb = (str(chk["value"]), sp, fk)
                                break
                        if found_fb:
                            break
                elif fb_mode == "terms":
                    terms = sorted([str(t).strip() for t in (fb_cfg.get("terms") or []) if str(t).strip()], key=len, reverse=True)
                    term_map = fb_cfg.get("termMap") or {}
                    for term in terms:
                        m = re.search(re.escape(term), masked, flags=re.IGNORECASE)
                        if not m:
                            continue
                        sp = m.group(0).strip()
                        # Check wider local context for excludeSpanPatterns (e.g. prevent matching inside electroplating/color compound)
                        ctx_start = max(0, m.start() - 3)
                        ctx_end = min(len(masked), m.end() + 2)
                        local_ctx = masked[ctx_start:ctx_end]
                        if fb_excludes and any(re.search(ep, local_ctx, flags=re.IGNORECASE) for ep in fb_excludes):
                            continue
                        target_val = str(term_map.get(term) or sp)
                        chk = _parse_slot_value(attr, target_val, compiled, span=sp, source_field=fk)
                        if chk["status"] == "ok" and chk.get("value"):
                            final_v = str(chk["value"])
                            if pcfg.get("canonicalizeToCoarse"):
                                v_ent = (compiled.vocab_by_attr_scope.get((code, "")) or {}).get(normalize_alias_key(final_v))
                                if v_ent is not None:
                                    final_v = v_ent.canonical_name
                                else:
                                    dc = derive_coarse_category(final_v, pcfg)
                                    if dc:
                                        final_v = dc
                            found_fb = (final_v, sp, fk)
                            break
                if found_fb:
                    break

            if found_fb:
                fb_val, fb_span, fb_fk = found_fb
                final_attrs[code] = {
                    "code": code,
                    "status": "ok",
                    "rawValue": fb_span,
                    "value": fb_val,
                    "values": [fb_val],
                    "parsedValue": {"category": fb_val, "sourceValue": fb_span} if pcfg.get("canonicalizeToCoarse") else fb_val,
                    "source": "text",
                    "sourceField": fb_fk,
                    "span": fb_span,
                }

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
