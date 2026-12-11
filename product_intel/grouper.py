"""Step 3 — Per-Attribute Configurable Grouping Engine.

Supports:
- Dependency ordering via `scopeAttrCode` (e.g. resolve `brand` before brand-scoped `model_no`)
- 4 grouping modes: `none` | `exact_dict` | `dict_then_llm_full` | `dict_then_recall_llm`
- 3-way union recall for large/open vocabularies:
  1. Lexical char / N-gram / Chinese Pinyin similarity
  2. Vector cosine similarity via optional Matryoshka Embedding model (e.g. WeMM-Embedding)
  3. Full SQLite alias text search
- Redirect chain resolution across merged groups + strictness controls + pending/active creation
"""

from __future__ import annotations

from difflib import SequenceMatcher
import json
import re
from typing import Any

from product_intel.model_client import ModelClient
from product_intel.parsers import normalize_alias_key
from product_intel.store import ProductIntelStore

try:
    from pypinyin import lazy_pinyin as _lazy_pinyin
except Exception:  # pragma: no cover - optional fallback
    _lazy_pinyin = None


def _to_pinyin_tokens(text: str) -> tuple[str, str]:
    """Return (full_pinyin, initials) for Chinese/mixed text."""
    norm = normalize_alias_key(text, strip_punctuation=True)
    if not norm:
        return "", ""
    if _lazy_pinyin is None:
        return norm, norm
    parts = _lazy_pinyin(norm)
    full = "".join(parts)
    initials = "".join(p[0] for p in parts if p)
    return full, initials


def _char_ngrams(text: str, n: int = 2) -> set[str]:
    if not text:
        return set()
    if len(text) <= n:
        return {text}
    return {text[i : i + n] for i in range(len(text) - n + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / float(union) if union else 0.0


def _lexical_similarity(query: str, candidate: str) -> float:
    q_norm = normalize_alias_key(query, strip_punctuation=True)
    c_norm = normalize_alias_key(candidate, strip_punctuation=True)
    if not q_norm or not c_norm:
        return 0.0
    if q_norm == c_norm:
        return 1.0

    seq_score = SequenceMatcher(None, q_norm, c_norm).ratio()
    bi_score = _jaccard(_char_ngrams(q_norm, 2), _char_ngrams(c_norm, 2))
    tri_score = _jaccard(_char_ngrams(q_norm, 3), _char_ngrams(c_norm, 3))
    sub_bonus = 0.25 if (q_norm in c_norm or c_norm in q_norm) else 0.0

    q_py, q_ini = _to_pinyin_tokens(q_norm)
    c_py, c_ini = _to_pinyin_tokens(c_norm)
    py_score = 0.0
    if q_py and c_py:
        if q_py == c_py:
            py_score = 0.95
        else:
            py_seq = SequenceMatcher(None, q_py, c_py).ratio()
            py_bi = _jaccard(_char_ngrams(q_py, 2), _char_ngrams(c_py, 2))
            ini_score = SequenceMatcher(None, q_ini, c_ini).ratio() if (q_ini and c_ini) else 0.0
            py_score = max(py_seq * 0.9, py_bi * 0.9, ini_score * 0.75)

    return min(1.0, max(seq_score, 0.55 * bi_score + 0.45 * tri_score, py_score) + sub_bonus)


def _dot(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _query_search_terms(raw_value: str) -> list[str]:
    clean = str(raw_value or "").strip()
    norm = normalize_alias_key(clean)
    compact = normalize_alias_key(clean, strip_punctuation=True)
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip()
        if len(t) >= 2 and t not in seen:
            seen.add(t)
            terms.append(t)

    _add(clean)
    _add(norm)
    _add(compact)
    for part in re.split(r"[\s\-_/.,;:()（）【】]+", clean):
        _add(part)
    # Add short sliding windows for CJK or compact model codes
    if len(compact) >= 3:
        _add(compact[:3])
        _add(compact[-3:])
    return terms[:8]


def topo_sort_attributes(attrs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order attributes so any `scopeAttrCode` parent resolves before its dependent children."""
    by_code = {a["code"]: a for a in attrs}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[dict[str, Any]] = []

    base_sorted = sorted(attrs, key=lambda a: (int(a.get("sortOrder", 0)), str(a["code"])))

    def _visit(code: str) -> None:
        if code in visited or code in visiting:
            return
        attr = by_code.get(code)
        if attr is None:
            return
        visiting.add(code)
        gcfg = attr.get("groupingConfig") or {}
        dep = str(gcfg.get("scopeAttrCode") or "").strip()
        if dep and dep in by_code and dep != code:
            _visit(dep)
        visiting.discard(code)
        visited.add(code)
        ordered.append(attr)

    for attr in base_sorted:
        _visit(attr["code"])
    return ordered


def _build_full_catalog_system_prompt(
    *,
    attr: dict[str, Any],
    scope_key: str,
    groups: list[dict[str, Any]],
    strictness: str,
) -> str:
    """Prefix-cache friendly static system prompt containing all active groups sorted by groupCode."""
    catalog = [
        {
            "groupCode": g["groupCode"],
            "canonicalName": g["canonicalName"],
            "aliases": [a["rawAlias"] for a in (g.get("aliases") or [])[:6]],
        }
        for g in sorted(groups, key=lambda x: str(x["groupCode"]))
    ]
    strict_rule = (
        "STRICT MODE: Prefer `NEW` over risky fuzzy merging. Only choose `MATCH` when the value clearly refers to the exact same canonical entity/identifier/model (never merge different model numbers, versions, or suffixes)."
        if strictness == "strict"
        else "NORMAL MODE: Choose `MATCH` when the value is a clear synonym, spelling variant, translation, or alias of an existing group; otherwise choose `NEW`."
    )
    return "\n".join(
        [
            "You are a product attribute canonicalization and grouping judge.",
            f"Attribute: code={attr['code']}, label={attr['label']}, valueType={attr.get('valueType', 'text')}.",
            f"Scope: {scope_key or 'global'}.",
            strict_rule,
            'Return STRICT JSON: {"decision": "MATCH"|"NEW", "groupCode": "<matched groupCode or null>", "canonicalName": "<clean canonical name if NEW>", "confidence": <0.0-1.0>, "reason": "<brief reason>"}',
            "",
            "Active Groups Catalog (sorted by groupCode):",
            json.dumps(catalog, ensure_ascii=False),
        ]
    )


def _build_recall_system_prompt(*, attr: dict[str, Any], strictness: str) -> str:
    strict_rule = (
        "STRICT MODE: Prefer `NEW` over risky fuzzy merging. Never merge distinct model numbers, specs, or sub-variants."
        if strictness == "strict"
        else "NORMAL MODE: Choose `MATCH` if the value is clearly equivalent to one of the candidate groups; otherwise choose `NEW`."
    )
    return "\n".join(
        [
            "You are a product attribute candidate-matching judge.",
            f"Attribute: code={attr['code']}, label={attr['label']}, valueType={attr.get('valueType', 'text')}.",
            strict_rule,
            "Select AT MOST ONE candidate group from the candidate list, or choose NEW to create a new canonical group.",
            'Return STRICT JSON: {"decision": "MATCH"|"NEW", "groupCode": "<matched groupCode or null>", "canonicalName": "<clean canonical name if NEW>", "confidence": <0.0-1.0>, "reason": "<brief reason>"}',
        ]
    )


async def _run_three_way_recall(
    *,
    store: ProductIntelStore,
    model_client: ModelClient,
    profile_id: str,
    attr_code: str,
    scope_key: str,
    raw_value: str,
    active_groups: list[dict[str, Any]],
    top_k: int,
    strict_identifier: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """3-way union recall: lexical (char/N-gram/pinyin) + vector embedding (optional) + alias SQL text search."""
    by_id = {g["id"]: g for g in active_groups}

    # Way 1: Lexical (char + N-gram + pinyin)
    min_lexical = 0.45 if strict_identifier else 0.05
    lexical_scored: list[tuple[float, str]] = []
    for g in active_groups:
        texts = [g["canonicalName"], *(a["rawAlias"] for a in (g.get("aliases") or []))]
        best = max((_lexical_similarity(raw_value, t) for t in texts if t), default=0.0)
        if best >= min_lexical:
            lexical_scored.append((best, g["id"]))
    lexical_scored.sort(key=lambda pair: pair[0], reverse=True)
    lexical_top = lexical_scored[:top_k]

    # Way 2: Vector embedding (optional Matryoshka WeMM-Embedding)
    vector_top: list[tuple[float, str]] = []
    vector_used = False
    vector_error: str | None = None
    if model_client.is_embedding_configured():
        try:
            missing_emb = [g for g in active_groups if not g.get("embedding")]
            texts_to_embed = [raw_value] + [
                f"{g['canonicalName']} {' '.join(a['rawAlias'] for a in (g.get('aliases') or [])[:4])}".strip()
                for g in missing_emb
            ]
            vectors = await model_client.embed_texts(texts_to_embed)
            if vectors:
                vector_used = True
                q_vec = vectors[0]
                for g, g_vec in zip(missing_emb, vectors[1:]):
                    g["embedding"] = g_vec
                    store.save_group_embedding(g["id"], g_vec)
                vec_scored: list[tuple[float, str]] = []
                for g in active_groups:
                    emb = g.get("embedding")
                    if isinstance(emb, list) and emb:
                        sim = _dot(q_vec, emb)
                        vec_scored.append((sim, g["id"]))
                vec_scored.sort(key=lambda pair: pair[0], reverse=True)
                vector_top = vec_scored[:top_k]
        except Exception as exc:
            vector_error = str(exc)

    # Way 3: Full alias text search in SQLite
    alias_ids = store.search_aliases_text(
        profile_id,
        attr_code,
        scope_key,
        _query_search_terms(raw_value),
        limit=top_k,
    )
    alias_hits = [gid for gid in alias_ids if gid in by_id]

    # Union with Reciprocal Rank Fusion (RRF)
    rrf_scores: dict[str, float] = {}
    for rank, (score, gid) in enumerate(lexical_top, start=1):
        rrf_scores[gid] = rrf_scores.get(gid, 0.0) + (1.0 / (20.0 + rank)) + score * 0.05
    for rank, (score, gid) in enumerate(vector_top, start=1):
        rrf_scores[gid] = rrf_scores.get(gid, 0.0) + (1.2 / (20.0 + rank)) + max(0.0, score) * 0.05
    for rank, gid in enumerate(alias_hits, start=1):
        rrf_scores[gid] = rrf_scores.get(gid, 0.0) + (1.0 / (20.0 + rank))

    ranked_ids = sorted(rrf_scores.keys(), key=lambda gid: rrf_scores[gid], reverse=True)[:top_k]
    # Fallback: for normal semantic enums, if union is empty (e.g. cross-language script), include up to top_k active groups.
    # For strict identifiers (like model numbers), NEVER force unrelated codes into LLM comparison.
    if not ranked_ids and active_groups and not strict_identifier:
        ranked_ids = [g["id"] for g in active_groups[:top_k]]

    candidates = [by_id[gid] for gid in ranked_ids if gid in by_id]
    recall_stats = {
        "lexicalCount": len(lexical_top),
        "vectorUsed": vector_used,
        "vectorCount": len(vector_top),
        "vectorError": vector_error,
        "aliasTextCount": len(alias_hits),
        "unionCount": len(candidates),
    }
    return candidates, recall_stats


_OCR_CONFUSION_TABLE = str.maketrans({"o": "0", "i": "1", "l": "1", "s": "5", "b": "8"})


def _strict_identifier_match_guard(value: str, group: dict[str, Any]) -> bool:
    """Deterministic safety net preventing small LLMs from merging completely unrelated model/SKU codes."""
    q = normalize_alias_key(value, strip_punctuation=True)
    if not q:
        return False
    q_ocr = q.translate(_OCR_CONFUSION_TABLE)
    texts = [group.get("canonicalName") or "", *(a.get("rawAlias") or "" for a in (group.get("aliases") or []))]
    for cand in texts:
        c = normalize_alias_key(cand, strip_punctuation=True)
        if not c:
            continue
        if q == c or q_ocr == c.translate(_OCR_CONFUSION_TABLE):
            return True
        if min(len(q), len(c)) >= 3 and (q in c or c in q):
            return True
        if SequenceMatcher(None, q, c).ratio() >= 0.65:
            return True
    return False


async def _group_single_value(
    *,
    store: ProductIntelStore,
    model_client: ModelClient,
    profile_id: str,
    attr: dict[str, Any],
    scope_key: str,
    raw_value: str,
    normalized_value: str,
    product_context: str,
) -> dict[str, Any]:
    mode = str(attr.get("groupingMode") or "none").strip().lower()
    gcfg = attr.get("groupingConfig") or {}
    strictness = "strict" if str(gcfg.get("strictness") or "normal").strip().lower() == "strict" else "normal"
    new_status = "pending" if str(gcfg.get("newGroupStatus") or "active").strip().lower() == "pending" else "active"
    model_tier = "advanced" if str(gcfg.get("modelTier") or "default").strip().lower() == "advanced" else "default"
    top_k = max(1, min(100, int(gcfg.get("topK") or 20)))
    strip_punct = bool((attr.get("parseConfig") or {}).get("stripPunctuation", False))

    if mode == "none":
        return {
            "groupId": None,
            "groupCode": None,
            "canonicalName": None,
            "scopeKey": scope_key,
            "path": "skipped",
            "candidatesCount": 0,
            "llmCalled": False,
            "created": False,
        }

    display_val = (normalized_value or raw_value).strip()
    norm_alias = normalize_alias_key(display_val, strip_punctuation=strip_punct)
    raw_norm_alias = normalize_alias_key(raw_value, strip_punctuation=strip_punct)

    # Step A: Exact alias dictionary lookup (0 LLM calls)
    for key in dict.fromkeys(k for k in (norm_alias, raw_norm_alias) if k):
        hit = store.lookup_alias(profile_id, attr["code"], scope_key, key)
        if hit is not None:
            return {
                "groupId": hit["id"],
                "groupCode": hit["groupCode"],
                "canonicalName": hit["canonicalName"],
                "status": hit["status"],
                "scopeKey": scope_key,
                "path": "dict_hit",
                "candidatesCount": 0,
                "llmCalled": False,
                "created": False,
            }

    if mode == "exact_dict":
        grp, created = store.create_group_for_value_atomic(
            profile_id=profile_id,
            attr_code=attr["code"],
            scope_key=scope_key,
            raw_value=display_val,
            normalized_alias=norm_alias or normalize_alias_key(display_val),
            canonical_name=display_val,
            status=new_status,
            alias_source="auto_exact",
        )
        path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_hit"
        return {
            "groupId": grp["id"],
            "groupCode": grp["groupCode"],
            "canonicalName": grp["canonicalName"],
            "status": grp["status"],
            "scopeKey": scope_key,
            "path": path,
            "candidatesCount": 0,
            "llmCalled": False,
            "created": created,
        }

    # Step B: Value cache lookup (0 LLM calls)
    cache_key = norm_alias or normalize_alias_key(display_val)
    cached_grp = store.lookup_value_cache(profile_id, attr["code"], scope_key, cache_key)
    if cached_grp is not None:
        return {
            "groupId": cached_grp["id"],
            "groupCode": cached_grp["groupCode"],
            "canonicalName": cached_grp["canonicalName"],
            "status": cached_grp["status"],
            "scopeKey": scope_key,
            "path": "cache_hit",
            "candidatesCount": 0,
            "llmCalled": False,
            "created": False,
        }

    # Step C: Fetch active groups in this scope
    active_groups = store.list_groups(
        profile_id=profile_id,
        attr_code=attr["code"],
        scope_key=scope_key,
        status="active",
        include_aliases=True,
        include_embeddings=(mode == "dict_then_recall_llm"),
    )

    if not active_groups:
        grp, created = store.create_group_for_value_atomic(
            profile_id=profile_id,
            attr_code=attr["code"],
            scope_key=scope_key,
            raw_value=display_val,
            normalized_alias=cache_key,
            canonical_name=display_val,
            status=new_status,
            alias_source="auto_new",
        )
        return {
            "groupId": grp["id"],
            "groupCode": grp["groupCode"],
            "canonicalName": grp["canonicalName"],
            "status": grp["status"],
            "scopeKey": scope_key,
            "path": ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_hit",
            "candidatesCount": 0,
            "llmCalled": False,
            "created": created,
        }

    recall_stats: dict[str, Any] | None = None
    if mode == "dict_then_llm_full":
        candidates = active_groups
        sys_prompt = _build_full_catalog_system_prompt(
            attr=attr,
            scope_key=scope_key,
            groups=candidates,
            strictness=strictness,
        )
        user_prompt = json.dumps(
            {
                "value": display_val,
                "rawValue": raw_value,
                "productContext": product_context[:600],
            },
            ensure_ascii=False,
        )
        llm_mode_path = "llm_full"
    else:
        strict_identifier = attr.get("valueType") == "identifier" and strictness == "strict"
        candidates, recall_stats = await _run_three_way_recall(
            store=store,
            model_client=model_client,
            profile_id=profile_id,
            attr_code=attr["code"],
            scope_key=scope_key,
            raw_value=display_val,
            active_groups=active_groups,
            top_k=top_k,
            strict_identifier=strict_identifier,
        )
        if not candidates:
            grp, created = store.create_group_for_value_atomic(
                profile_id=profile_id,
                attr_code=attr["code"],
                scope_key=scope_key,
                raw_value=display_val,
                normalized_alias=cache_key,
                canonical_name=display_val,
                status=new_status,
                alias_source="recall_empty_new",
            )
            store.save_value_cache(
                profile_id=profile_id,
                attr_code=attr["code"],
                scope_key=scope_key,
                normalized_value=cache_key,
                group_id=grp["id"],
                source_path="recall_empty_new",
            )
            path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_hit"
            return {
                "groupId": grp["id"],
                "groupCode": grp["groupCode"],
                "canonicalName": grp["canonicalName"],
                "status": grp["status"],
                "scopeKey": scope_key,
                "path": path,
                "candidatesCount": 0,
                "recallStats": recall_stats,
                "llmCalled": False,
                "created": created,
            }
        sys_prompt = _build_recall_system_prompt(attr=attr, strictness=strictness)
        cand_list = [
            {
                "groupCode": g["groupCode"],
                "canonicalName": g["canonicalName"],
                "aliases": [a["rawAlias"] for a in (g.get("aliases") or [])[:6]],
            }
            for g in candidates
        ]
        user_prompt = json.dumps(
            {
                "scopeKey": scope_key or "global",
                "value": display_val,
                "rawValue": raw_value,
                "candidates": cand_list,
                "productContext": product_context[:600],
            },
            ensure_ascii=False,
        )
        llm_mode_path = "llm_recall"

    llm_res = await model_client.chat_completion(
        static_system_prompt=sys_prompt,
        user_content=user_prompt,
        tier=model_tier,
        thinking=(model_tier == "advanced" and bool((model_client.settings.get("advancedModel") or {}).get("enableThinking", True))),
        expect_json=True,
    )
    decision_obj = llm_res.parsedJson if isinstance(llm_res.parsedJson, dict) else {}
    decision = str(decision_obj.get("decision") or "NEW").strip().upper()
    chosen_code = str(decision_obj.get("groupCode") or "").strip()
    try:
        conf = float(decision_obj.get("confidence", 0.9 if decision == "MATCH" else 0.8))
    except (TypeError, ValueError):
        conf = 0.8
    reason = str(decision_obj.get("reason") or "").strip()

    min_conf = float(gcfg.get("minMatchConfidence", 0.85 if strictness == "strict" else 0.6))
    cand_by_code = {g["groupCode"]: g for g in candidates}

    matched_group: dict[str, Any] | None = None
    if decision == "MATCH" and chosen_code and conf >= min_conf:
        matched_group = cand_by_code.get(chosen_code)
        if matched_group is None:
            matched_group = store.resolve_group_by_code(profile_id, attr["code"], scope_key, chosen_code)
        elif matched_group.get("status") == "merged":
            matched_group = store.resolve_group_redirect(matched_group["id"])

    if matched_group is not None and attr.get("valueType") == "identifier" and strictness == "strict":
        if not _strict_identifier_match_guard(display_val, matched_group):
            matched_group = None
            reason = f"Rejected strict identifier merge ({display_val} != {chosen_code}): {reason}".strip()

    if matched_group is not None:
        store.save_value_cache(
            profile_id=profile_id,
            attr_code=attr["code"],
            scope_key=scope_key,
            normalized_value=cache_key,
            group_id=matched_group["id"],
            source_path=llm_mode_path,
        )
        return {
            "groupId": matched_group["id"],
            "groupCode": matched_group["groupCode"],
            "canonicalName": matched_group["canonicalName"],
            "status": matched_group["status"],
            "scopeKey": scope_key,
            "path": llm_mode_path,
            "candidatesCount": len(candidates),
            "recallStats": recall_stats,
            "confidence": round(conf, 4),
            "reason": reason,
            "model": llm_res.model,
            "llmCalled": True,
            "created": False,
        }

    # Create new group
    canon_name = str(decision_obj.get("canonicalName") or display_val).strip() or display_val
    grp, created = store.create_group_for_value_atomic(
        profile_id=profile_id,
        attr_code=attr["code"],
        scope_key=scope_key,
        raw_value=display_val,
        normalized_alias=cache_key,
        canonical_name=canon_name,
        status=new_status,
        alias_source=llm_mode_path,
    )
    store.save_value_cache(
        profile_id=profile_id,
        attr_code=attr["code"],
        scope_key=scope_key,
        normalized_value=cache_key,
        group_id=grp["id"],
        source_path=llm_mode_path,
    )
    path = ("created_pending" if grp["status"] == "pending" else "created_active") if created else "dict_hit"
    return {
        "groupId": grp["id"],
        "groupCode": grp["groupCode"],
        "canonicalName": grp["canonicalName"],
        "status": grp["status"],
        "scopeKey": scope_key,
        "path": path,
        "llmMode": llm_mode_path,
        "candidatesCount": len(candidates),
        "recallStats": recall_stats,
        "confidence": round(conf, 4),
        "reason": reason,
        "model": llm_res.model,
        "llmCalled": True,
        "created": created,
    }


async def group_extracted_attributes(
    *,
    store: ProductIntelStore,
    model_client: ModelClient,
    profile_id: str,
    enabled_attrs: list[dict[str, Any]],
    extracted_attrs: dict[str, dict[str, Any]],
    product_context: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run Step 3 grouping in topological `scopeAttrCode` order.

    Returns `(groups_map, grouping_trace_map)`.
    """
    ordered_attrs = topo_sort_attributes(enabled_attrs)
    groups_out: dict[str, Any] = {}
    traces_out: dict[str, Any] = {}

    for attr in ordered_attrs:
        code = attr["code"]
        ext = extracted_attrs.get(code) or {}
        mode = str(attr.get("groupingMode") or "none").strip().lower()
        gcfg = attr.get("groupingConfig") or {}

        # Resolve scope_key from parent scopeAttrCode if configured
        scope_attr = str(gcfg.get("scopeAttrCode") or "").strip()
        scope_key = ""
        if scope_attr:
            parent_grp = groups_out.get(scope_attr)
            if isinstance(parent_grp, dict) and parent_grp.get("groupCode"):
                scope_key = f"{scope_attr}:{parent_grp['groupCode']}"
            elif isinstance(parent_grp, list) and parent_grp and isinstance(parent_grp[0], dict) and parent_grp[0].get("groupCode"):
                scope_key = f"{scope_attr}:{parent_grp[0]['groupCode']}"
            else:
                parent_ext = extracted_attrs.get(scope_attr) or {}
                parent_norm = parent_ext.get("normalizedValue")
                if isinstance(parent_norm, str) and parent_norm.strip():
                    scope_key = f"{scope_attr}:raw:{normalize_alias_key(parent_norm)}"
                else:
                    scope_key = f"{scope_attr}:__unscoped__"

        if mode == "none" or ext.get("status") == "missing" or ext.get("rawValue") is None:
            traces_out[code] = {
                "path": "skipped",
                "scopeKey": scope_key,
                "groupCode": None,
                "canonicalName": None,
                "candidatesCount": 0,
                "llmCalled": False,
                "created": False,
                "reason": "grouping_disabled" if mode == "none" else "value_missing",
            }
            continue

        if attr.get("multiValue"):
            raw_list = ext["rawValue"] if isinstance(ext["rawValue"], list) else [ext["rawValue"]]
            norm_list = ext["normalizedValue"] if isinstance(ext["normalizedValue"], list) else [ext["normalizedValue"]]
            grouped_items: list[dict[str, Any]] = []
            for idx, rval in enumerate(raw_list):
                nval = norm_list[idx] if idx < len(norm_list) else str(rval)
                res = await _group_single_value(
                    store=store,
                    model_client=model_client,
                    profile_id=profile_id,
                    attr=attr,
                    scope_key=scope_key,
                    raw_value=str(rval),
                    normalized_value=str(nval or rval),
                    product_context=product_context,
                )
                grouped_items.append(res)
            groups_out[code] = [
                {
                    "groupId": item["groupId"],
                    "groupCode": item["groupCode"],
                    "canonicalName": item["canonicalName"],
                    "scopeKey": item["scopeKey"],
                    "status": item.get("status"),
                }
                for item in grouped_items
                if item.get("groupCode")
            ]
            traces_out[code] = {
                "multiValue": True,
                "items": grouped_items,
                "path": grouped_items[0]["path"] if grouped_items else "skipped",
                "groupCode": [i["groupCode"] for i in grouped_items if i.get("groupCode")],
                "canonicalName": [i["canonicalName"] for i in grouped_items if i.get("canonicalName")],
                "candidatesCount": sum(int(i.get("candidatesCount") or 0) for i in grouped_items),
                "llmCalled": any(bool(i.get("llmCalled")) for i in grouped_items),
                "created": any(bool(i.get("created")) for i in grouped_items),
            }
            continue

        raw_str = str(ext["rawValue"])
        norm_str = str(ext["normalizedValue"] or raw_str)
        res = await _group_single_value(
            store=store,
            model_client=model_client,
            profile_id=profile_id,
            attr=attr,
            scope_key=scope_key,
            raw_value=raw_str,
            normalized_value=norm_str,
            product_context=product_context,
        )
        groups_out[code] = {
            "groupId": res["groupId"],
            "groupCode": res["groupCode"],
            "canonicalName": res["canonicalName"],
            "scopeKey": res["scopeKey"],
            "status": res.get("status"),
        }
        traces_out[code] = res

    return groups_out, traces_out
