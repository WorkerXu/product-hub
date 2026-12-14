"""Domain-agnostic V4 primary sale-object router (CPU rules + at most one 4B call).

All category definitions, sale-object vocabularies, structural signatures,
standalone-part cues, and routing instructions come strictly from the compiled
V4 profile configuration. Zero domain words are hardcoded in this module.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from product_intel.store import ProfileMaintenanceError
from product_intel.v4_jobs import Conflict
from product_intel.image_prep import (
    acquire_and_prepare_image,
    decode_rgb_image,
    encode_pil_image,
    load_image_bytes,
    record_image_not_attempted,
)
from product_intel.model_client import ModelClient, ModelClientError, ModelReplayMissError
from product_intel.parsers import normalize_alias_key
from product_intel.replay_bundle import ReplayError, get_active_replay_context, logical_call_scope
from product_intel.v4_compiled_rules import (
    CompiledBindingMeta,
    CompiledRouteIndex,
    CompiledTerminalThresholdRule,
)
from product_intel.v4_parsers import (
    is_explicit_other,
    is_unknown_value,
    nfkc_clean,
    normalize_loose,
)
from product_intel.v4_profile import CompiledV4Profile


_NESTED_SEG_SPLIT_RE = re.compile(r"[;；\n]+")
_NESTED_KV_RE = re.compile(r"^([^:：]{1,32})\s*[:：]\s*(.+)$")
_THRESHOLD_CLAUSE_SPLIT_RE = re.compile(r"[,，;；\n/／]+")
_THRESHOLD_NUM_UNIT_RE = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*([A-Za-z][A-Za-z0-9]*|[\u4e00-\u9fff]+)?")
_IMAGE_FETCH_FAULT_STATUSES = frozenset(
    {
        "download_timeout",
        "download_http_error",
        "download_transport_error",
        "download_empty",
        "download_too_large",
        "decode_error",
        "file_not_found",
    }
)


def _extract_max_converted_measure(
    raw_val: Any,
    unit_conversions: dict[str, float],
    default_unit: str = "",
    *,
    require_explicit_unit: bool = True,
    compiled_rule: CompiledTerminalThresholdRule | None = None,
) -> float | None:
    """Parse one or more numeric axes from a structured field and return max converted scalar.

    Only units explicitly declared in `unit_conversions` are accepted. Numbers carrying an
    explicit unknown/non-matching unit (e.g. weight) are always ignored and never inherit
    another axis's unit or `default_unit`. When `require_explicit_unit` is True, bare numbers
    without a declared unit (or without a trailing declared unit in the same axis expression)
    are ignored.
    """
    s = nfkc_clean(raw_val)
    if not s:
        return None
    if compiled_rule is not None:
        conv_map = compiled_rule.conv_map
        cjk_keys = compiled_rule.cjk_keys
        axis_split_re = compiled_rule.axis_split_re
        fallback_unit = compiled_rule.fallback_unit
    else:
        conv_map = {nfkc_clean(k).casefold(): float(v) for k, v in (unit_conversions or {}).items() if nfkc_clean(k)}
        if not conv_map:
            return None
        cjk_keys = tuple(sorted((k for k in conv_map if any("\u4e00" <= ch <= "\u9fff" for ch in k)), key=len, reverse=True))
        ascii_keys = sorted((k for k in conv_map if k.isascii()), key=len, reverse=True)
        unit_x_alt = "".join(rf"(?<={re.escape(k)})[xX](?=\s*\d)|" for k in ascii_keys)
        axis_split_re = re.compile(
            rf"\s*(?:[×*＊]|{unit_x_alt}(?<![A-Za-z])[xX](?=\s*(?:\d|[^\d\s,]{{1,4}}\s*[:：=]?\s*\d))|\bby\b)\s*",
            flags=re.IGNORECASE,
        )
        fallback_unit = ""
        if not require_explicit_unit and default_unit:
            du = nfkc_clean(default_unit).casefold()
            if du in conv_map:
                fallback_unit = du

    def _match_declared_unit(tail: str) -> tuple[str | None, bool]:
        """Return (matched_unit_key, has_explicit_unit_token)."""
        t = nfkc_clean(tail).casefold()
        if not t:
            return (None, False)
        if t.isascii():
            return (t if t in conv_map else None, True)
        for ck in cjk_keys:
            if t.startswith(ck):
                return (ck, True)
        return (None, True)

    vals: list[float] = []
    for clause in _THRESHOLD_CLAUSE_SPLIT_RE.split(s):
        clause = clause.strip()
        if not clause:
            continue
        axis_segs = [seg.strip() for seg in axis_split_re.split(clause) if seg.strip()]
        if not axis_segs:
            continue
        if len(axis_segs) >= 2:
            # Multi-axis expression (e.g. "12 x 15 u"): each segment represents one axis.
            # Bare axes may share a trailing valid declared unit from the same axis expression,
            # while any axis with an explicit non-matching unit (e.g. "120w") is rejected.
            seg_entries: list[tuple[float, str | None, bool]] = []
            for seg in axis_segs:
                ms = list(_THRESHOLD_NUM_UNIT_RE.finditer(seg))
                if not ms:
                    continue
                m = ms[-1]
                try:
                    num = float(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                matched_u, has_u = _match_declared_unit(m.group(2) or "")
                seg_entries.append((num, matched_u, has_u))
            shared_axis_u = ""
            for _, matched_u, _ in reversed(seg_entries):
                if matched_u:
                    shared_axis_u = matched_u
                    break
            for num, matched_u, has_u in seg_entries:
                if matched_u:
                    vals.append(num * conv_map[matched_u])
                elif not has_u:
                    eff_u = shared_axis_u or fallback_unit
                    if eff_u:
                        vals.append(num * conv_map[eff_u])
        else:
            # Single non-axis clause (e.g. "135u", "40u 120w", "135"): evaluate each token strictly.
            for m in _THRESHOLD_NUM_UNIT_RE.finditer(axis_segs[0]):
                try:
                    num = float(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                matched_u, has_u = _match_declared_unit(m.group(2) or "")
                if matched_u:
                    vals.append(num * conv_map[matched_u])
                elif not has_u and fallback_unit:
                    vals.append(num * conv_map[fallback_unit])
    return max(vals) if vals else None


def extract_record_fields(
    record: dict[str, Any],
    binding: dict[str, Any] | None,
    *,
    binding_meta: CompiledBindingMeta | None = None,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Extract whitelisted flattened text fields, nested KV pairs, and image refs from a record.

    Returns `(field_texts, nested_kv, images)`.
    Never exposes ignored internal IDs, prices, or timestamps declared in fieldContracts.
    """
    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    raw_text = nfkc_clean(record.get("text") or "")
    raw_images = [str(r).strip() for r in (record.get("images") or []) if str(r or "").strip()]

    if binding_meta is not None:
        text_fields: Any = binding_meta.text_fields
        image_fields: Any = binding_meta.image_fields
        image_fields_set: Any = binding_meta.image_fields_set
        ignore_fields: Any = binding_meta.ignore_fields
        nested_map_fields: Any = binding_meta.nested_map_fields
        labeled_text_fields: Any = binding_meta.labeled_text_fields
    else:
        contracts = (binding or {}).get("fieldContracts") or {}
        text_fields = [str(f).strip() for f in ((binding or {}).get("textFields") or []) if str(f).strip()]
        image_fields = [str(f).strip() for f in ((binding or {}).get("imageFields") or []) if str(f).strip()]
        image_fields_set = set(image_fields)
        ignore_fields = {str(f).strip() for f in (contracts.get("ignoreFields") or []) if str(f).strip()}
        nested_map_fields = set(contracts.get("nestedMapFields") or [])
        labeled_text_fields = set(contracts.get("labeledTextFields") or [])

    field_texts: dict[str, str] = {}
    nested_kv: dict[str, str] = {}
    images: list[str] = []
    seen_imgs: set[str] = set()

    for img in raw_images:
        if img not in seen_imgs:
            seen_imgs.add(img)
            images.append(img)

    if isinstance(raw_item, dict):
        # Collect images from binding imageFields when not already provided
        if image_fields:
            for ifk in image_fields:
                iv = raw_item.get(ifk)
                if isinstance(iv, str) and iv.strip():
                    if iv.strip() not in seen_imgs:
                        seen_imgs.add(iv.strip())
                        images.append(iv.strip())
                elif isinstance(iv, list):
                    for sub in iv:
                        if isinstance(sub, str) and sub.strip() and sub.strip() not in seen_imgs:
                            seen_imgs.add(sub.strip())
                            images.append(sub.strip())

        allowed_keys = text_fields if text_fields else [
            str(k) for k in raw_item.keys()
            if str(k) not in ignore_fields and str(k) not in image_fields_set
        ]

        def _flatten_dict(prefix: str, obj: dict[str, Any]) -> None:
            for nk, nv in obj.items():
                sk = nfkc_clean(nk)
                if not sk or nv is None:
                    continue
                if isinstance(nv, dict):
                    _flatten_dict(f"{prefix}.{sk}", nv)
                elif isinstance(nv, list):
                    joined = "、".join(nfkc_clean(x) for x in nv if nfkc_clean(x))
                    if joined:
                        field_texts[f"{prefix}.{sk}"] = joined
                        nested_kv.setdefault(sk, joined)
                else:
                    sv = nfkc_clean(nv)
                    if sv and not sv.startswith(("http://", "https://", "data:image/")):
                        field_texts[f"{prefix}.{sk}"] = sv
                        nested_kv.setdefault(sk, sv)

        for key in allowed_keys:
            if key in ignore_fields or key not in raw_item:
                continue
            val = raw_item.get(key)
            if val is None:
                continue
            if isinstance(val, dict):
                if key in nested_map_fields or not text_fields:
                    _flatten_dict(key, val)
                else:
                    _flatten_dict(key, val)
                continue
            if isinstance(val, list):
                cleaned_items = [nfkc_clean(x) for x in val if nfkc_clean(x)]
                if cleaned_items:
                    field_texts[key] = "、".join(cleaned_items)
                continue
            sv = nfkc_clean(val)
            if not sv or sv.startswith(("http://", "https://", "data:image/")):
                continue
            field_texts[key] = sv
            if key in labeled_text_fields and (":" in sv or "：" in sv):
                for seg in _NESTED_SEG_SPLIT_RE.split(sv):
                    m = _NESTED_KV_RE.match(seg.strip())
                    if m:
                        nk = nfkc_clean(m.group(1))
                        nv = nfkc_clean(m.group(2))
                        if nk and nv:
                            nested_kv.setdefault(nk, nv)
                            field_texts.setdefault(f"{key}.{nk}", nv)

    if not field_texts and raw_text:
        field_texts["text"] = raw_text

    return field_texts, nested_kv, images


def format_listing_for_prompt(field_texts: dict[str, str], *, max_field_chars: int = 800) -> str:
    """Format whitelisted record fields cleanly without truncating away trailing fields."""
    lines: list[str] = []
    for fk, fv in field_texts.items():
        if not fv:
            continue
        snippet = fv if len(fv) <= max_field_chars else fv[:max_field_chars]
        lines.append(f"[{fk}] {snippet}")
    return "\n".join(lines) if lines else "(empty listing)"


def _mask_modifier_terms(text: str, modifier_ignore_terms: list[str] | None) -> str:
    """Replace declared compound modifier phrases with spaces so they never trigger part/escalation cues."""
    clean = nfkc_clean(text)
    if not clean or not modifier_ignore_terms:
        return clean
    low = clean.casefold()
    chars = list(clean)
    used = [False] * len(low)
    ignore_cands = sorted(
        dict.fromkeys(nfkc_clean(m).casefold() for m in modifier_ignore_terms if nfkc_clean(m)),
        key=len,
        reverse=True,
    )
    for m_low in ignore_cands:
        mlen = len(m_low)
        pos = 0
        while True:
            hit = low.find(m_low, pos)
            if hit == -1:
                break
            end = hit + mlen
            pos = hit + 1
            if any(used[hit:end]):
                continue
            for i in range(hit, end):
                used[i] = True
                chars[i] = " "
    return "".join(chars)


def _fold_text(text: str, compiled: CompiledV4Profile) -> str:
    s = nfkc_clean(text)
    if not s:
        return s
    cr = compiled.compiled_route
    if cr is not None:
        return cr.fold_fn(s) if cr.fold_fn is not None else s
    if compiled.lexicon is not None:
        s = compiled.lexicon.fold_trad_to_simp(s)
    extra_map = (compiled.global_config or {}).get("extraTradToSimpMap")
    if isinstance(extra_map, dict) and extra_map:
        s = s.translate(str.maketrans({str(k): str(v) for k, v in extra_map.items() if len(str(k)) == 1}))
    return s


def _mask_modifier_terms_compiled(clean: str, low: str, cr: CompiledRouteIndex) -> str:
    """Fast first-char indexed modifier masking identical to `_mask_modifier_terms`."""
    if not clean or not cr.modifier_by_first_char:
        return clean
    matched_mods: list[tuple[int, str, int]] = []
    by_fc = cr.modifier_by_first_char
    for ch in set(low):
        bucket = by_fc.get(ch)
        if not bucket:
            continue
        for item in bucket:
            if item[1] in low:
                matched_mods.append(item)
    if not matched_mods:
        return clean
    matched_mods.sort(key=lambda x: x[0])
    chars = list(clean)
    used = [False] * len(low)
    for _rank, m_low, mlen in matched_mods:
        pos = 0
        while True:
            hit = low.find(m_low, pos)
            if hit == -1:
                break
            end = hit + mlen
            pos = hit + 1
            if any(used[hit:end]):
                continue
            for i in range(hit, end):
                used[i] = True
                chars[i] = " "
    return "".join(chars)


def _find_non_overlapping_term_matches_compiled(
    text: str,
    cr: CompiledRouteIndex,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Fast first-char indexed term scanner bit-for-bit identical to `_find_non_overlapping_term_matches`."""
    clean = nfkc_clean(text)
    if not clean:
        return {}, {}
    low = clean.casefold()
    low_len = len(low)
    low_chars = set(low)
    used = [False] * low_len

    # Mask compound modifier phrases longest-first
    if cr.modifier_by_first_char:
        matched_mods: list[tuple[int, str, int]] = []
        mod_fc = cr.modifier_by_first_char
        for ch in low_chars:
            bucket = mod_fc.get(ch)
            if bucket:
                for item in bucket:
                    if item[1] in low:
                        matched_mods.append(item)
        if matched_mods:
            matched_mods.sort(key=lambda x: x[0])
            for _rank, m_low, mlen in matched_mods:
                pos = 0
                while True:
                    hit = low.find(m_low, pos)
                    if hit == -1:
                        break
                    end = hit + mlen
                    pos = hit + 1
                    if any(used[hit:end]):
                        continue
                    for i in range(hit, end):
                        used[i] = True

    # Gather ONLY sale candidates whose text actually occurs in `low`, sorted by exact precomputed rank
    matched_cands: list[tuple[int, int, str, str, str, bool]] = []
    sale_fc = cr.sale_by_first_char
    for ch in low_chars:
        bucket = sale_fc.get(ch)
        if bucket:
            for item in bucket:
                if item[2] in low:
                    matched_cands.append(item)
    if not matched_cands:
        return {}, {}
    matched_cands.sort(key=lambda x: x[0])

    primary_hits: dict[str, list[str]] = {}
    series_hits: dict[str, list[str]] = {}
    suffix_lows = cr.series_suffixes_low
    terminal_cat = cr.terminal_category

    for _rank, length, t_low, t_orig, cat, is_ascii_word in matched_cands:
        start = 0
        while True:
            pos = low.find(t_low, start)
            if pos == -1:
                break
            end = pos + length
            start = pos + 1
            if any(used[pos:end]):
                continue
            if is_ascii_word:
                if pos > 0 and low[pos - 1].isascii() and low[pos - 1].isalnum():
                    continue
                if end < low_len and low[end].isascii() and low[end].isalnum():
                    continue
            for i in range(pos, end):
                used[i] = True
            after = low[end:].lstrip(" ")
            is_series_ctx = (cat != terminal_cat) and any(after.startswith(sfx) for sfx in suffix_lows)
            bucket = series_hits if is_series_ctx else primary_hits
            bucket.setdefault(cat, [])
            if t_orig not in bucket[cat]:
                bucket[cat].append(t_orig)

    return primary_hits, series_hits


def _find_non_overlapping_term_matches(
    text: str,
    terms_by_cat: dict[str, list[str]],
    series_suffixes: list[str],
    *,
    modifier_ignore_terms: list[str] | None = None,
    non_series_demotable_cats: set[str] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Longest-first non-overlapping term scan separating primary hits from series-context hits.

    First masks any declared `modifier_ignore_terms` (compound design modifiers that mention
    another category as a detail rather than the primary sale object). Never demotes hits
    belonging to `non_series_demotable_cats` (such as the terminal out-of-scope category)
    into `series_hits` even when followed by a series suffix.
    """
    clean = nfkc_clean(text)
    if not clean:
        return {}, {}
    low = clean.casefold()
    used = [False] * len(low)

    # Mask compound modifier phrases longest-first before scanning primary sale-object terms
    ignore_cands = sorted(
        dict.fromkeys(nfkc_clean(m).casefold() for m in (modifier_ignore_terms or []) if nfkc_clean(m)),
        key=len,
        reverse=True,
    )
    for m_low in ignore_cands:
        mlen = len(m_low)
        pos = 0
        while True:
            hit = low.find(m_low, pos)
            if hit == -1:
                break
            end = hit + mlen
            pos = hit + 1
            if any(used[hit:end]):
                continue
            for i in range(hit, end):
                used[i] = True

    candidates: list[tuple[int, str, str, str]] = []
    for cat, terms in terms_by_cat.items():
        for t in terms or []:
            tc = nfkc_clean(t)
            if tc:
                candidates.append((len(tc), tc.casefold(), tc, cat))
    candidates.sort(key=lambda x: (-x[0], x[2]))

    primary_hits: dict[str, list[str]] = {}
    series_hits: dict[str, list[str]] = {}
    suffix_lows = [nfkc_clean(s).casefold() for s in series_suffixes if nfkc_clean(s)]
    no_demote = non_series_demotable_cats or set()

    for length, t_low, t_orig, cat in candidates:
        start = 0
        while True:
            pos = low.find(t_low, start)
            if pos == -1:
                break
            end = pos + length
            start = pos + 1
            if any(used[pos:end]):
                continue
            # Check ASCII word boundary when term is pure ASCII letters/digits
            if t_low.isascii() and t_low.replace(" ", "").isalnum():
                if pos > 0 and low[pos - 1].isascii() and low[pos - 1].isalnum():
                    continue
                if end < len(low) and low[end].isascii() and low[end].isalnum():
                    continue
            for i in range(pos, end):
                used[i] = True
            after = low[end:].lstrip(" ")
            is_series_ctx = (cat not in no_demote) and any(after.startswith(sfx) for sfx in suffix_lows)
            bucket = series_hits if is_series_ctx else primary_hits
            bucket.setdefault(cat, [])
            if t_orig not in bucket[cat]:
                bucket[cat].append(t_orig)

    return primary_hits, series_hits


def _resolve_source_category_clue(
    compiled: CompiledV4Profile,
    raw_item: dict[str, Any] | None,
    binding: dict[str, Any] | None,
    *,
    binding_meta: CompiledBindingMeta | None = None,
) -> tuple[str | None, str, bool]:
    """Map raw source category field to canonical category clue and flag mixed/untrusted buckets."""
    cr = compiled.compiled_route
    if cr is not None:
        hints = cr.route_hints
        alias_to_cat = cr.source_category_alias_to_cat
    else:
        route_cfg = compiled.route_config
        hints = tuple(str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h))
        aliases_by_cat = route_cfg.get("sourceCategoryAliases") or {}
        alias_to_cat = {}
        for cat, vals in aliases_by_cat.items():
            alias_to_cat[normalize_alias_key(str(cat))] = str(cat)
            for v in vals or []:
                nk = normalize_alias_key(str(v))
                if nk:
                    alias_to_cat[nk] = str(cat)

    if binding_meta is not None:
        mixed_set: Any = binding_meta.mixed_source_categories
    else:
        contracts = (binding or {}).get("fieldContracts") or {}
        mixed_set = {normalize_alias_key(str(x)) for x in (contracts.get("mixedSourceCategories") or []) if str(x).strip()}

    raw_vals: list[str] = []
    if isinstance(raw_item, dict):
        for h in hints:
            v = _fold_text(raw_item.get(h), compiled)
            if v:
                raw_vals.append(v)

    is_mixed = any(normalize_alias_key(v) in mixed_set for v in raw_vals)
    for rv in raw_vals:
        mapped = alias_to_cat.get(normalize_alias_key(rv))
        if mapped:
            return mapped, rv, is_mixed
    return None, (raw_vals[0] if raw_vals else ""), is_mixed


def _evaluate_structural_signatures(
    compiled: CompiledV4Profile,
    raw_item: dict[str, Any] | None,
    nested_kv: dict[str, str],
    desc_text: str,
    *,
    norm_nested: dict[str, str] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Count populated exclusive structured fields and whole-product cues per branch."""
    cr = compiled.compiled_route
    field_hits_by_cat: dict[str, int] = {}
    cue_hits_by_cat: dict[str, int] = {}
    desc_low = nfkc_clean(desc_text).casefold()

    if norm_nested is None:
        norm_nested = {normalize_alias_key(k): v for k, v in nested_kv.items()}
    if cr is not None:
        for spec in cr.structural_signatures:
            f_hits = 0
            if isinstance(raw_item, dict):
                for fk in spec.fields:
                    val = raw_item.get(fk)
                    if not is_unknown_value(
                        val,
                        unknown_sentinels=compiled.unknown_sentinels,
                        default_negative_sentinels=compiled.default_negative_sentinels,
                    ) and not is_explicit_other(val, compiled.explicit_other_tokens):
                        f_hits += 1
            for nk_norm in spec.nested_spec_keys_norm:
                nv = norm_nested.get(nk_norm)
                if nv and not is_unknown_value(
                    nv,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                ) and not is_explicit_other(nv, compiled.explicit_other_tokens):
                    f_hits += 1
            if f_hits > 0:
                field_hits_by_cat[spec.category] = f_hits

            c_hits = 0
            for cc in spec.whole_product_cues_low:
                if cc in desc_low:
                    c_hits += 1
            if c_hits > 0:
                cue_hits_by_cat[spec.category] = c_hits
        return field_hits_by_cat, cue_hits_by_cat

    sigs = compiled.route_config.get("branchStructuralSignatures") or {}
    for cat, spec in sigs.items():
        if not isinstance(spec, dict):
            continue
        f_hits = 0
        if isinstance(raw_item, dict):
            for fk in spec.get("fields") or []:
                val = raw_item.get(str(fk))
                if not is_unknown_value(
                    val,
                    unknown_sentinels=compiled.unknown_sentinels,
                    default_negative_sentinels=compiled.default_negative_sentinels,
                ) and not is_explicit_other(val, compiled.explicit_other_tokens):
                    f_hits += 1
        for nk in spec.get("nestedSpecKeys") or []:
            nv = norm_nested.get(normalize_alias_key(str(nk)))
            if nv and not is_unknown_value(
                nv,
                unknown_sentinels=compiled.unknown_sentinels,
                default_negative_sentinels=compiled.default_negative_sentinels,
            ) and not is_explicit_other(nv, compiled.explicit_other_tokens):
                f_hits += 1
        if f_hits > 0:
            field_hits_by_cat[str(cat)] = f_hits

        c_hits = 0
        for cue in spec.get("wholeProductCues") or []:
            cc = nfkc_clean(cue).casefold()
            if cc and cc in desc_low:
                c_hits += 1
        if c_hits > 0:
            cue_hits_by_cat[str(cat)] = c_hits

    return field_hits_by_cat, cue_hits_by_cat


def route_cpu(
    compiled: CompiledV4Profile,
    record: dict[str, Any],
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    binding: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deterministic CPU routing pass. Returns decision dict with `resolved: bool`."""
    cr = compiled.compiled_route
    route_cfg = compiled.route_config
    terminal_cat = compiled.terminal_category
    target_set = cr.target_set if cr is not None else set(compiled.target_categories)
    raw_item = record.get("item") if isinstance(record.get("item"), dict) else None
    b_ds = str((binding or {}).get("datasetName") or "")
    bmeta = cr.bindings_meta.get(b_ds) if (cr is not None and b_ds) else None
    contracts = (binding or {}).get("fieldContracts") or {}

    if bmeta is not None:
        desc_fields = bmeta.desc_fields
    else:
        desc_fields = tuple(str(f) for f in (contracts.get("descriptiveTextFields") or []) if str(f))
    if desc_fields:
        desc_parts = [field_texts[f] for f in desc_fields if field_texts.get(f)]
    else:
        r_hints_set = cr.route_hints_set if cr is not None else set(compiled.route_attr.get("sourceFieldHints") or [])
        desc_parts = [v for k, v in field_texts.items() if k not in r_hints_set]
    desc_text = _fold_text(" ".join(desc_parts), compiled)
    desc_low = desc_text.casefold()

    norm_nested_kv = {normalize_alias_key(k): v for k, v in nested_kv.items()}
    source_clue, raw_source_cat, source_is_mixed = _resolve_source_category_clue(
        compiled, raw_item, binding, binding_meta=bmeta
    )
    field_hits_by_cat, cue_hits_by_cat = _evaluate_structural_signatures(
        compiled, raw_item, nested_kv, desc_text, norm_nested=norm_nested_kv
    )

    if cr is not None:
        desc_masked = _mask_modifier_terms_compiled(desc_text, desc_low, cr)
        desc_masked_low = desc_masked.casefold()
        always_escalate = [fx for fx, fx_low in cr.always_escalate if fx_low in desc_masked_low]
        part_cues = [fx for fx, fx_low in cr.standalone_part_cues if fx_low in desc_masked_low]
        primary_hits, series_hits = _find_non_overlapping_term_matches_compiled(desc_text, cr)
        direct_terminal_set = cr.direct_terminal_set
        gift_cues = [fx for fx, fx_low in cr.gift_context_cues if fx_low in desc_low]
        override_source_cats = cr.override_source_cats
        override_source_terms = cr.override_source_terms
        sig_min_field = {s.category: s.min_field_hits for s in cr.structural_signatures}
        sig_min_cue = {s.category: s.min_whole_cue_hits for s in cr.structural_signatures}
        struct_matched_cats = [
            cat for cat, hits in field_hits_by_cat.items()
            if hits >= sig_min_field.get(cat, 2)
        ]
        whole_cue_matched_cats = [
            cat for cat, hits in cue_hits_by_cat.items()
            if hits >= sig_min_cue.get(cat, 2)
        ]
    else:
        modifier_ignores = [_fold_text(str(s), compiled) for s in (route_cfg.get("modifierIgnoreTerms") or [])]
        desc_masked = _mask_modifier_terms(desc_text, modifier_ignores)
        desc_masked_low = desc_masked.casefold()
        always_escalate = [
            _fold_text(x, compiled)
            for x in (route_cfg.get("alwaysEscalateSubstrings") or [])
            if _fold_text(x, compiled) and _fold_text(x, compiled).casefold() in desc_masked_low
        ]
        part_cues = [
            _fold_text(x, compiled)
            for x in (route_cfg.get("standalonePartCues") or [])
            if _fold_text(x, compiled) and _fold_text(x, compiled).casefold() in desc_masked_low
        ]
        sale_terms = route_cfg.get("saleObjectTerms") or {}
        series_suffixes = [_fold_text(str(s), compiled) for s in (route_cfg.get("seriesContextSuffixes") or [])]
        primary_hits, series_hits = _find_non_overlapping_term_matches(
            desc_text,
            sale_terms,
            series_suffixes,
            modifier_ignore_terms=modifier_ignores,
            non_series_demotable_cats={terminal_cat},
        )
        direct_terminal_set = {
            normalize_alias_key(_fold_text(str(t), compiled))
            for t in (route_cfg.get("directTerminalTerms") or [])
            if str(t).strip()
        }
        gift_cues = [
            _fold_text(x, compiled)
            for x in (route_cfg.get("giftContextCues") or [])
            if _fold_text(x, compiled) and _fold_text(x, compiled).casefold() in desc_low
        ]
        override_source_cats = {
            str(c).strip()
            for c in (route_cfg.get("overrideSourceCategories") or [])
            if str(c).strip()
        }
        override_source_terms = {
            str(cat).strip(): {
                normalize_alias_key(_fold_text(str(t), compiled))
                for t in (terms or [])
                if str(t).strip()
            }
            for cat, terms in (route_cfg.get("overrideSourceTerms") or {}).items()
        }
        sigs = route_cfg.get("branchStructuralSignatures") or {}
        struct_matched_cats = [
            cat for cat, hits in field_hits_by_cat.items()
            if hits >= int((sigs.get(cat) or {}).get("minFieldHits", 2))
        ]
        whole_cue_matched_cats = [
            cat for cat, hits in cue_hits_by_cat.items()
            if hits >= int((sigs.get(cat) or {}).get("minWholeCueHits", 2))
        ]

    trace: dict[str, Any] = {
        "sourceClue": source_clue,
        "rawSourceCategory": raw_source_cat or None,
        "sourceIsMixed": source_is_mixed,
        "primaryTermHits": primary_hits,
        "seriesTermHits": series_hits,
        "structuralFieldHits": field_hits_by_cat,
        "wholeProductCueHits": cue_hits_by_cat,
        "alwaysEscalateHits": always_escalate,
        "standalonePartCues": part_cues,
        "giftContextCues": gift_cues,
    }

    primary_cats = list(primary_hits.keys())
    primary_target_cats = [c for c in primary_cats if c in target_set]
    terminal_hit_terms = list(primary_hits.get(terminal_cat) or [])
    has_terminal_hit = bool(terminal_hit_terms)

    # 0a. Declarative field-pattern terminal overrides (e.g. non-target series/title cues under a target source category)
    ds_default_hint = bmeta.dataset_default_category_hint if bmeta is not None else (str(contracts.get("datasetDefaultCategoryHint") or "").strip() or None)
    context_cats = {c for c in [source_clue, ds_default_hint, *struct_matched_cats, *primary_target_cats] if c}
    if cr is not None:
        for prule in cr.terminal_pattern_overrides:
            if prule.req_cats and not (context_cats & prule.req_cats):
                continue
            matched_pat_info: tuple[str, str] | None = None
            for rf in prule.fields:
                fval = field_texts.get(rf)
                if not fval and isinstance(raw_item, dict):
                    fval = nfkc_clean(raw_item.get(rf))
                if not fval:
                    continue
                folded_fv = _fold_text(fval, compiled)
                if prule.exclude_patterns and any(ep.search(folded_fv) for ep in prule.exclude_patterns):
                    continue
                for pat_rx in prule.patterns:
                    m_ov = pat_rx.search(folded_fv)
                    if m_ov:
                        matched_pat_info = (rf, m_ov.group(0))
                        break
                if matched_pat_info:
                    break
            if matched_pat_info:
                trace["terminalPatternOverride"] = {"field": matched_pat_info[0], "match": matched_pat_info[1]}
                return {
                    "resolved": True,
                    "category": prule.target_category,
                    "reason": prule.reason,
                    "needImage": False,
                    "trace": trace,
                }
        for trule in cr.terminal_thresholds:
            if trule.req_cats and not (context_cats & trule.req_cats):
                continue
            cand_vals: list[tuple[str, Any]] = []
            if isinstance(raw_item, dict):
                for fk in trule.fields:
                    v_raw = raw_item.get(fk)
                    if v_raw not in (None, ""):
                        cand_vals.append((fk, v_raw))
            for nk_orig, nk_norm in trule.nested_keys:
                nv = norm_nested_kv.get(nk_norm)
                if nv:
                    cand_vals.append((nk_orig, nv))
            for src_k, raw_v in cand_vals:
                max_v = _extract_max_converted_measure(raw_v, {}, compiled_rule=trule)
                if max_v is not None and max_v > trule.gt_num:
                    trace["terminalThresholdOverride"] = {"field": src_k, "value": max_v, "gt": trule.gt_num}
                    return {
                        "resolved": True,
                        "category": trule.target_category,
                        "reason": trule.reason,
                        "needImage": False,
                        "trace": trace,
                    }
    else:
        for rule in route_cfg.get("terminalFieldPatternOverrides") or []:
            if not isinstance(rule, dict):
                continue
            req_cats = {str(c).strip() for c in (rule.get("whenSourceOrSignatureCategories") or []) if str(c).strip()}
            if req_cats and not (context_cats & req_cats):
                continue
            r_fields = [str(f).strip() for f in (rule.get("fields") or []) if str(f).strip()]
            pats = [str(p) for p in (rule.get("patterns") or []) if str(p).strip()]
            excl_pats = [str(p) for p in (rule.get("excludePatterns") or []) if str(p).strip()]
            if not r_fields or not pats:
                continue
            matched_pat_info = None
            for rf in r_fields:
                fval = field_texts.get(rf)
                if not fval and isinstance(raw_item, dict):
                    fval = nfkc_clean(raw_item.get(rf))
                if not fval:
                    continue
                folded_fv = _fold_text(fval, compiled)
                if excl_pats and any(re.search(ep, folded_fv, flags=re.IGNORECASE) for ep in excl_pats):
                    continue
                for pat in pats:
                    m_ov = re.search(pat, folded_fv, flags=re.IGNORECASE)
                    if m_ov:
                        matched_pat_info = (rf, m_ov.group(0))
                        break
                if matched_pat_info:
                    break
            if matched_pat_info:
                target_ov = str(rule.get("targetCategory") or terminal_cat).strip() or terminal_cat
                trace["terminalPatternOverride"] = {"field": matched_pat_info[0], "match": matched_pat_info[1]}
                return {
                    "resolved": True,
                    "category": target_ov,
                    "reason": str(rule.get("reason") or "cpu_terminal_field_pattern"),
                    "needImage": False,
                    "trace": trace,
                }

        # 0b. Declarative structured numeric threshold overrides (e.g. out-of-range physical dimensions -> terminal category)
        for rule in route_cfg.get("terminalFieldThresholds") or []:
            if not isinstance(rule, dict):
                continue
            req_cats = {str(c).strip() for c in (rule.get("whenSourceOrSignatureCategories") or []) if str(c).strip()}
            if req_cats and not (context_cats & req_cats):
                continue
            gt_val = rule.get("gt")
            if gt_val is None:
                continue
            gt_num = float(gt_val)
            u_conv = rule.get("unitConversions") or {}
            def_u = str(rule.get("defaultUnit") or "").strip()
            req_explicit_u = bool(rule.get("requireExplicitUnit", not bool(def_u)))
            cand_vals = []
            if isinstance(raw_item, dict):
                for fk in rule.get("fields") or []:
                    fks = str(fk).strip()
                    if fks and raw_item.get(fks) not in (None, ""):
                        cand_vals.append((fks, raw_item.get(fks)))
            for nk in rule.get("nestedKeys") or []:
                nv = norm_nested_kv.get(normalize_alias_key(str(nk)))
                if nv:
                    cand_vals.append((str(nk), nv))
            for src_k, raw_v in cand_vals:
                max_v = _extract_max_converted_measure(
                    raw_v,
                    u_conv,
                    default_unit=def_u,
                    require_explicit_unit=req_explicit_u,
                )
                if max_v is not None and max_v > gt_num:
                    target_ov = str(rule.get("targetCategory") or terminal_cat).strip() or terminal_cat
                    trace["terminalThresholdOverride"] = {"field": src_k, "value": max_v, "gt": gt_num}
                    return {
                        "resolved": True,
                        "category": target_ov,
                        "reason": str(rule.get("reason") or "cpu_terminal_field_threshold"),
                        "needImage": False,
                        "trace": trace,
                    }

    # 1. Always-escalate boundary substrings (containers/boxes/compatibility parts) -> 4B
    if always_escalate:
        return {
            "resolved": False,
            "category": None,
            "reason": "always_escalate_cue",
            "needImage": True,
            "hideSourceCategory": True,
            "trace": trace,
        }

    # 2. Unambiguous out-of-scope terminal sale-object hit (zero target nouns, zero gift cues) -> CPU resolves directly!
    if (
        has_terminal_hit
        and not primary_target_cats
        and not gift_cues
        and direct_terminal_set
        and all(normalize_alias_key(t) in direct_terminal_set for t in terminal_hit_terms)
    ):
        return {
            "resolved": True,
            "category": terminal_cat,
            "reason": "cpu_unambiguous_terminal_object",
            "needImage": False,
            "trace": trace,
        }

    # 3. If standalone-part cues appear in text:
    if part_cues:
        # Complete product backed by strong structural signature OR whole-product cues with no conflicting category
        if (
            len(struct_matched_cats) == 1
            and not has_terminal_hit
            and all(c == struct_matched_cats[0] for c in primary_target_cats)
        ):
            chosen = struct_matched_cats[0]
            return {
                "resolved": True,
                "category": chosen,
                "reason": "cpu_structural_signature_with_part_mention",
                "needImage": False,
                "trace": trace,
            }
        if (
            len(whole_cue_matched_cats) == 1
            and not has_terminal_hit
            and all(c == whole_cue_matched_cats[0] for c in primary_target_cats)
            and (source_clue is None or source_clue == whole_cue_matched_cats[0])
        ):
            chosen = whole_cue_matched_cats[0]
            return {
                "resolved": True,
                "category": chosen,
                "reason": "cpu_whole_product_cues_with_part_mention",
                "needImage": False,
                "trace": trace,
            }
        return {
            "resolved": False,
            "category": None,
            "reason": "standalone_part_or_container_cue",
            "needImage": not bool(primary_target_cats),
            "hideSourceCategory": True,
            "trace": trace,
        }

    # 4. Remaining terminal category hit (ambiguous container/gift/conflict) -> escalate to 4B without noisy source category
    if has_terminal_hit:
        return {
            "resolved": False,
            "category": None,
            "reason": "terminal_term_hit",
            "needImage": True,
            "hideSourceCategory": True,
            "trace": trace,
        }

    # 5. Multi-category conflict in primary terms -> escalate to 4B (with image when available, hiding noisy source category)
    if len(primary_target_cats) >= 2:
        return {
            "resolved": False,
            "category": None,
            "reason": "multi_category_conflict",
            "needImage": True,
            "hideSourceCategory": True,
            "trace": trace,
        }

    # 6. Strong exclusive structural signature (e.g. >=2 branch-specific spec fields) with zero conflicts
    if len(struct_matched_cats) == 1:
        chosen = struct_matched_cats[0]
        if not primary_target_cats or primary_target_cats == [chosen]:
            if source_clue is None or source_clue == chosen or source_is_mixed:
                return {
                    "resolved": True,
                    "category": chosen,
                    "reason": "cpu_structural_signature",
                    "needImage": False,
                    "trace": trace,
                }

    # 7. Single unambiguous primary sale-object term hit
    if len(primary_target_cats) == 1:
        chosen = primary_target_cats[0]
        other_series_cats = [c for c in series_hits.keys() if c != chosen]
        if other_series_cats:
            return {
                "resolved": False,
                "category": None,
                "reason": "series_context_conflict",
                "needImage": False,
                "hideSourceCategory": False,
                "trace": trace,
            }
        # Explicit primary sale-object resolves on CPU when agreeing with source, source is missing/mixed,
        # OR chosen category/term is configured to override platform source category misfiling.
        chosen_override_terms = override_source_terms.get(chosen) or set()
        has_override_term = bool(
            chosen_override_terms
            and any(normalize_alias_key(_fold_text(t, compiled)) in chosen_override_terms for t in (primary_hits.get(chosen) or []))
        )
        if (
            source_clue is None
            or source_clue == chosen
            or source_is_mixed
            or chosen in override_source_cats
            or has_override_term
        ):
            return {
                "resolved": True,
                "category": chosen,
                "reason": "cpu_unambiguous_sale_object",
                "needImage": False,
                "trace": trace,
            }
        # Contradicts a non-mixed source category -> escalate to 4B with image and hide noisy source category
        return {
            "resolved": False,
            "category": None,
            "reason": "source_category_conflict",
            "needImage": True,
            "hideSourceCategory": True,
            "trace": trace,
        }

    # 8. Whole-product cues without explicit sale-object noun (e.g. title has spec markers + agreeing source category)
    if len(whole_cue_matched_cats) == 1 and source_clue == whole_cue_matched_cats[0] and not source_is_mixed:
        return {
            "resolved": True,
            "category": whole_cue_matched_cats[0],
            "reason": "cpu_whole_product_cues",
            "needImage": False,
            "trace": trace,
        }

    # 9. No sale-object noun in text (e.g., brand + model only, or mixed/broad source category) -> 4B WITH image!
    # Keep source category visible when text-only; hide mixed source category only when an image is actually attached.
    return {
        "resolved": False,
        "category": None,
        "reason": "no_sale_object_text",
        "needImage": True,
        "hideSourceCategory": False,
        "trace": trace,
    }


def build_v4_route_prompt_and_schema(compiled: CompiledV4Profile) -> tuple[str, dict[str, Any]]:
    """Build deterministic, domain-agnostic 4B routing prompt and strict JSON schema from profile config."""
    if compiled.route_prompt_schema is not None:
        return compiled.route_prompt_schema
    route_cfg = compiled.route_config
    target_cats = list(compiled.target_categories)
    terminal_cat = compiled.terminal_category
    descs = route_cfg.get("categoryDescriptions") or {}
    guidance = nfkc_clean(route_cfg.get("routeGuidance") or compiled.route_attr.get("extractionHint") or "")

    cat_lines = []
    for cname in [*target_cats, terminal_cat]:
        d = nfkc_clean(descs.get(cname) or "")
        cat_lines.append(f'- "{cname}"' + (f": {d}" if d else ""))

    allowed_enum = [*target_cats, terminal_cat, "MISSING"]
    sys_prompt = (
        "You are a strict e-commerce primary sale-object router.\n"
        "Determine the ACTUAL primary physical product being offered for sale and assign it to exactly ONE declared category.\n\n"
        "Declared Categories:\n"
        + "\n".join(cat_lines)
        + (f"\n\nRouting Rules:\n{guidance}" if guidance else "")
        + "\n\nOUTPUT CONTRACT:\n"
        "1. `saleObject`: concise generic noun of the actual physical product being sold — NEVER copy the brand name, model code, or full title! When an image is attached and text only has brand/model, identify the physical product directly from the image.\n"
        "2. `evidence`: brief exact text phrase or visual description of the physical object supporting `saleObject`.\n"
        f"3. `relation`: `whole_product` if the item belongs to ANY declared target category (including standalone items explicitly listed inside a target category's description or Routing Rules above); "
        f"`standalone_part_or_container` ONLY if it is a standalone part/box/container explicitly assigned to \"{terminal_cat}\"; "
        f"`out_of_scope` if it is an unrelated product belonging to \"{terminal_cat}\"; "
        "`unknown` ONLY if neither text nor image identifies the object.\n"
        f"4. `category`: exact category name from {json.dumps(allowed_enum, ensure_ascii=False)}, determined STRICTLY from `saleObject` and the Routing Rules above (NEVER blindly follow source category metadata!). "
        "ALWAYS check every declared target category's description and Routing Rules FIRST — if `saleObject` is explicitly listed under a declared target category, output THAT target category (NEVER "
        f"\"{terminal_cat}\"). Use \"{terminal_cat}\" ONLY for items explicitly assigned to \"{terminal_cat}\" or outside all target categories. "
        "Use \"MISSING\" ONLY when neither text nor image gives enough evidence to recognize the item.\n"
        "5. `textImageConflict`: true ONLY if explicit text title and main image clearly depict two completely unrelated product types; otherwise false.\n"
        "6. `confidence`: `high`, `medium`, or `low`.\n"
        "Return strict JSON matching the schema with no extra text."
    )

    schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "v4_route_classification",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "saleObject": {"type": "string"},
                    "evidence": {"type": "string"},
                    "relation": {
                        "type": "string",
                        "enum": ["whole_product", "standalone_part_or_container", "out_of_scope", "unknown"],
                    },
                    "category": {"type": "string", "enum": allowed_enum},
                    "textImageConflict": {"type": "boolean"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": [
                    "saleObject",
                    "evidence",
                    "relation",
                    "category",
                    "textImageConflict",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        },
    }
    compiled.route_prompt_schema = (sys_prompt, schema)
    return sys_prompt, schema


async def route_record_v4(
    *,
    compiled: CompiledV4Profile,
    record: dict[str, Any],
    field_texts: dict[str, str],
    nested_kv: dict[str, str],
    images: list[str],
    binding: dict[str, Any] | None,
    model_client: ModelClient,
    http_client: httpx.AsyncClient | None = None,
    sem_secondary: asyncio.Semaphore | None = None,
    allow_visual_routing: bool = True,
    strict_image_faults: bool = False,
    call_tracker: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Execute V4 primary sale-object routing: CPU first, at most ONE 4B call on ambiguity."""
    cpu_res = route_cpu(compiled, record, field_texts, nested_kv, binding)
    if cpu_res["resolved"]:
        return {
            "status": "ok",
            "category": cpu_res["category"],
            "method": "cpu",
            "reason": cpu_res["reason"],
            "calls4b": 0,
            "calls4bText": 0,
            "calls4bImage": 0,
            "trace": cpu_res["trace"],
        }

    # V4 budget invariant: ambiguous routing MUST use the secondary 4B model and never
    # silently fall back to the primary 9B model (at most 1x 4B and 1x 9B per record).
    if not model_client.has_secondary_model():
        raise ModelClientError(
            "Secondary 4B routing model is unavailable; refusing to fall back to primary 9B model.",
            error_type="secondary_model_unavailable",
        )

    sys_prompt, schema = build_v4_route_prompt_and_schema(compiled)
    use_image = bool(allow_visual_routing and cpu_res.get("needImage") and images)
    image_used = False
    image_note: str | None = None

    # Omit noisy raw source category fields whenever routing escalated on a boundary/conflict,
    # or when an image is actually attached for a mixed no-sale-object bucket.
    source_is_mixed = bool((cpu_res.get("trace") or {}).get("sourceIsMixed"))
    cr = compiled.compiled_route
    route_hints_set = (
        cr.route_hints_set
        if cr is not None
        else {str(h) for h in (compiled.route_attr.get("sourceFieldHints") or []) if str(h)}
    )

    def _build_listing(hide_src: bool) -> str:
        if hide_src:
            pf = {k: v for k, v in field_texts.items() if k not in route_hints_set}
            if pf:
                return format_listing_for_prompt(pf)
        return format_listing_for_prompt(field_texts)

    base_hide_source_cat = bool(cpu_res.get("hideSourceCategory"))
    listing_str = _build_listing(base_hide_source_cat)
    user_content: str | list[dict[str, Any]] = f"Product listing:\n{listing_str}"

    image_processed_sha256: str | None = None
    image_raw_sha256: str | None = None

    with logical_call_scope("v4.route"):
        if use_image:
            from product_intel.v4_fault_injection import (
                get_active_fault_controller,
                get_active_fault_record_id,
            )

            fault_ctrl = get_active_fault_controller()
            fault_rid = get_active_fault_record_id()
            record_has_image_fault = bool(
                fault_ctrl is not None and fault_ctrl.peek_image_fault(fault_rid) is not None
            )
            eff_strict_image_faults = bool(strict_image_faults or record_has_image_fault)
            if record_has_image_fault and (
                http_client is None or not str(images[0]).startswith(("http://", "https://"))
            ):
                assert fault_ctrl is not None
                fault_ctrl.consume_image_fault(fault_rid, via="router_image_gate")
                raise ModelClientError(
                    f"Injected A11 image_fetch_failed fault for record '{fault_rid}'",
                    error_type="image_fetch_failed",
                )

            max_px = int(compiled.pixel_params.get("maxModelPixels") or (256 * 28 * 28))
            min_short = int(compiled.pixel_params.get("minOriginalShortEdgePx") or 100)
            try:
                acquire = getattr(model_client, "acquire_image", acquire_and_prepare_image)
                acq = await acquire(
                    images[0],
                    image_index=0,
                    http_client=http_client,
                    timeout=15.0,
                    budget_mode="standard",
                    max_pixels=max_px,
                    min_pixels=0,
                    min_short_edge_px=min_short,
                    output_format="JPEG",
                    jpeg_quality=88,
                    failure_branch="failed" if eff_strict_image_faults else "fallback_text_only",
                    logical_call="v4.route",
                )
                image_raw_sha256 = acq.rawSha256
                image_processed_sha256 = acq.processedSha256
                if acq.status == "attached" and acq.prepared is not None:
                    prep = acq.prepared
                    img_hide = base_hide_source_cat or (source_is_mixed and cpu_res.get("reason") == "no_sale_object_text")
                    img_listing_str = _build_listing(img_hide)
                    user_content = [
                        {"type": "image_url", "image_url": {"url": prep.dataUrl}},
                        {
                            "type": "text",
                            "text": (
                                "Look carefully at the product image FIRST to identify the actual physical item being sold (never copy brand/model into saleObject), then combine with the listing text to choose the exact declared category.\n"
                                f"Product listing:\n{img_listing_str}"
                            ),
                        },
                    ]
                    image_used = True
                    image_note = f"attached({prep.processedSize[0]}x{prep.processedSize[1]})"
                elif acq.status == "size_gate_skipped" and acq.originalSize is not None:
                    image_note = f"skipped_small_image({acq.originalSize[0]}x{acq.originalSize[1]})"
                else:
                    if eff_strict_image_faults and acq.status in _IMAGE_FETCH_FAULT_STATUSES:
                        raise ModelClientError(
                            f"Image fetch failed ({acq.status}): {acq.errorMessage or acq.status}",
                            error_type="image_fetch_failed",
                        )
                    image_note = f"image_load_error({acq.errorMessage or acq.status})"
                    user_content = f"Product listing:\n{_build_listing(base_hide_source_cat)}"
            except (ReplayError, ModelReplayMissError, ModelClientError, ProfileMaintenanceError, Conflict):
                raise
            except Exception as exc:
                if eff_strict_image_faults:
                    raise ModelClientError(
                        f"Image fetch exception: {exc}",
                        error_type="image_fetch_failed",
                    ) from exc
                # Image unavailable or corrupted: fall back to text-only routing.
                image_note = f"image_load_error({exc})"
                user_content = f"Product listing:\n{_build_listing(base_hide_source_cat)}"
        elif get_active_replay_context() is not None:
            reason = (
                "visual_disabled"
                if not allow_visual_routing
                else ("not_needed" if not cpu_res.get("needImage") else "no_image")
            )
            record_image_not_attempted(
                image_index=0,
                reason=reason,
                branch="fallback_text_only",
                logical_call="v4.route",
            )

        async def _invoke_4b() -> Any:
            if call_tracker is not None:
                call_tracker["calls4b"] = int(call_tracker.get("calls4b", 0)) + 1
                if image_used:
                    call_tracker["calls4bImage"] = int(call_tracker.get("calls4bImage", 0)) + 1
                else:
                    call_tracker["calls4bText"] = int(call_tracker.get("calls4bText", 0)) + 1
            return await model_client.chat_completion(
                static_system_prompt=sys_prompt,
                user_content=user_content,
                tier="advanced",
                thinking=False,
                expect_json=True,
                max_completion_tokens_override=220,
                response_format=schema,
                temperature_override=0.0,
                strict_mode=True,
                required_json_keys=[
                    "saleObject",
                    "evidence",
                    "relation",
                    "category",
                    "textImageConflict",
                    "confidence",
                ],
            )

        if sem_secondary is not None:
            async with sem_secondary:
                res = await _invoke_4b()
        else:
            res = await _invoke_4b()

    parsed = res.parsedJson
    valid_cats = set(compiled.target_categories) | {compiled.terminal_category}
    raw_cat = nfkc_clean(parsed.get("category"))
    relation = nfkc_clean(parsed.get("relation")).lower()
    conflict = bool(parsed.get("textImageConflict"))
    sale_object = _fold_text(str(parsed.get("saleObject") or ""), compiled)

    if conflict:
        final_cat = "MISSING"
        reason = "text_image_conflict"
    elif raw_cat in valid_cats:
        final_cat = raw_cat
        reason = f"4b_{relation}"
    elif relation in ("standalone_part_or_container", "out_of_scope"):
        final_cat = compiled.terminal_category
        reason = f"4b_{relation}_mapped_terminal"
    else:
        final_cat = "MISSING"
        reason = "4b_missing"

    # Deterministic CPU verification of 4B's saleObject against profile saleObjectTerms / directTerminalTerms
    reconciled_from: str | None = None
    if not conflict and sale_object:
        terminal_cat = compiled.terminal_category
        if cr is not None:
            target_set = cr.target_set
            direct_terminal_set = cr.direct_terminal_set
            override_source_cats = cr.override_source_cats
            override_source_terms = cr.override_source_terms
            so_primary, _ = _find_non_overlapping_term_matches_compiled(sale_object, cr)
        else:
            route_cfg = compiled.route_config
            target_set = set(compiled.target_categories)
            sale_terms = route_cfg.get("saleObjectTerms") or {}
            series_suffixes = [_fold_text(str(s), compiled) for s in (route_cfg.get("seriesContextSuffixes") or [])]
            modifier_ignores = [_fold_text(str(s), compiled) for s in (route_cfg.get("modifierIgnoreTerms") or [])]
            direct_terminal_set = {
                normalize_alias_key(_fold_text(str(t), compiled))
                for t in (route_cfg.get("directTerminalTerms") or [])
                if str(t).strip()
            }
            override_source_cats = {
                str(c).strip()
                for c in (route_cfg.get("overrideSourceCategories") or [])
                if str(c).strip()
            }
            override_source_terms = {
                str(cat).strip(): {
                    normalize_alias_key(_fold_text(str(t), compiled))
                    for t in (terms or [])
                    if str(t).strip()
                }
                for cat, terms in (route_cfg.get("overrideSourceTerms") or {}).items()
            }
            so_primary, _ = _find_non_overlapping_term_matches(
                sale_object,
                sale_terms,
                series_suffixes,
                modifier_ignore_terms=modifier_ignores,
                non_series_demotable_cats={terminal_cat},
            )
        so_targets = [c for c in so_primary.keys() if c in target_set]
        so_term_hits = list(so_primary.get(terminal_cat) or [])
        if (
            so_term_hits
            and not so_targets
            and direct_terminal_set
            and all(normalize_alias_key(_fold_text(t, compiled)) in direct_terminal_set for t in so_term_hits)
            and final_cat != terminal_cat
        ):
            reconciled_from = final_cat
            final_cat = terminal_cat
            reason = "4b_sale_object_verified_terminal"
        elif len(so_targets) == 1 and not so_term_hits:
            so_cat = so_targets[0]
            has_ov_term = any(
                normalize_alias_key(_fold_text(t, compiled)) in (override_source_terms.get(so_cat) or set())
                for t in (so_primary.get(so_cat) or [])
            )
            if so_cat != final_cat and (
                final_cat in (terminal_cat, "MISSING")
                or so_cat in override_source_cats
                or has_ov_term
            ):
                reconciled_from = final_cat
                final_cat = so_cat
                reason = "4b_sale_object_reconciled"

    return {
        "status": "ok",
        "category": final_cat,
        "method": "4b_image" if image_used else "4b_text",
        "reason": reason,
        "calls4b": 1,
        "calls4bText": 0 if image_used else 1,
        "calls4bImage": 1 if image_used else 0,
        "trace": {
            "cpu": cpu_res["trace"],
            "escalateReason": cpu_res["reason"],
            "imageNote": image_note,
            "imageRawSha256": image_raw_sha256,
            "imageProcessedSha256": image_processed_sha256,
            "model": res.model,
            "latencyMs": res.latencyMs,
            "decision": parsed,
            **({"reconciledFrom": reconciled_from} if reconciled_from else {}),
        },
    }
