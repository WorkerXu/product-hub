"""V4 M2 Phase C pure-text dual-model voting generator, executor, importer, and adjudicator.

Implements M2 design §6.1 and attr-spec §§1.2, 5, 7:
- ALL M2 9B (WeMM-Ecom-9B-FP8) and 4B (Qwen3-VL-4B-Instruct-FP8) voting requests are strictly
  pure text constructed ONLY from a text-field whitelist.
- Outbound payloads are hard-asserted by `assert_pure_text_vote_payload` to contain ZERO images,
  ZERO URLs, ZERO base64 `data:image/`, ZERO OCR, and ZERO visual descriptions (enforcing
  attr-spec §1.2 text-only attributes as well as M2 design §6.1(3)).
- Both models receive identical blind prompts & target options; neither sees the other's vote.
- Vote import adjudicates `vote_status` cleanly into:
    * `agree`: action, attr_code, brand_scope, representative target_concept_id, and necessary
      conditions all match AND pass brand-scope, multi-target, and protected-feature checks.
    * `disagree`: action/target/granularity/condition mismatch, cross-brand confusion, same-brand
      multi-target conflict, or protected-feature/hierarchy conflict.
    * `missing_vote` (缺票), `failed` (失败, incl. contaminated image votes), `abstain` (弃权),
      and `pending` (未投) tracked separately.
- Zero GPU calls during unit tests (supports injectable `httpx.AsyncBaseTransport` or mock/recorded JSONL).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Iterable, Mapping

import httpx

from geefox_actuator.models.events import utc_now_iso
from product_intel.model_client import parse_json_strict, split_reasoning_and_content
from product_intel.store import ProductIntelStore
from product_intel.v4_grouping import _attr_granularity, _passes_protected_feature_guard
from product_intel.v4_m2_release import (
    CompiledM2Release,
    build_base_m2_release_from_lexicon,
    format_scope_key,
)
from product_intel.v4_profile import CompiledV4Profile


DEFAULT_MODEL_9B = "WeMM-Ecom-9B-FP8"
DEFAULT_MODEL_4B = "Qwen3-VL-4B-Instruct-FP8"

VALID_VOTE_ACTIONS = frozenset({"approve_alias", "reject", "abstain", "new_concept"})

_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "image",
        "images",
        "image_url",
        "image_urls",
        "input_image",
        "imageRefs",
        "image_refs",
        "thumbnail",
        "thumbnail_raw",
        "ocr",
        "ocr_text",
        "image_caption",
        "visual_description",
        "visual_caption",
    }
)
_FORBIDDEN_SNIPPET_FIELD_RE = re.compile(
    r"(?:^|_|-)(?:image|images|img|imgs|pic|pics|photo|photos|thumb|thumbnail|cover|gallery|ocr|caption|visual|url|urls)(?:$|_|\d)",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_DATA_IMAGE_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,", re.IGNORECASE)
_VISUAL_LEAK_RE = re.compile(r"(?:image_url|input_image|visual_description|image_caption|ocr_text|看图描述)", re.IGNORECASE)


class VotePayloadContaminationError(ValueError):
    """Raised when an outbound voting payload violates the strict pure-text invariant."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def is_spec_text_only_attr(m2_release: CompiledM2Release, attr_code: str) -> bool:
    """Return True iff `attr_code` is strictly text-only per public lexicon R2.2/open-value policy."""
    lex = m2_release.lexicon
    if attr_code in lex.open_value_rules:
        if lex.open_value_rules[attr_code].evidence_policy == "text_or_structured_only":
            return True
    if lex.vision_allowed_attributes:
        if any(attr_code in allowed for allowed in lex.vision_allowed_attributes.values()):
            return False
        return True
    return True


def _sanitize_text_for_vote(raw: Any, max_len: int = 180) -> str:
    """Strip any URLs, data:image strings, and visual markers from a whitelisted text snippet."""
    s = str(raw or "").strip()
    if not s:
        return ""
    s = _DATA_IMAGE_RE.sub("", s)
    s = _URL_RE.sub("", s)
    s = _VISUAL_LEAK_RE.sub("", s)
    s = " ".join(s.split())
    if len(s) > max_len:
        s = s[:max_len] + "..."
    return s


def sanitize_sample_for_pure_text_vote(sample: Mapping[str, Any]) -> dict[str, Any]:
    """Construct a strict pure-text sample view using ONLY whitelisted text fields (never imageRefs/URLs/OCR)."""
    clean_snippets: dict[str, str] = {}
    raw_snips = sample.get("fieldSnippets")
    if isinstance(raw_snips, Mapping):
        for fk, fv in raw_snips.items():
            fk_s = str(fk or "").strip()
            if not fk_s or _FORBIDDEN_SNIPPET_FIELD_RE.search(fk_s):
                continue
            cleaned_v = _sanitize_text_for_vote(fv, max_len=160)
            if cleaned_v:
                clean_snippets[fk_s] = cleaned_v

    return {
        "sourceDataset": _sanitize_text_for_vote(sample.get("sourceDataset"), max_len=64),
        "category": _sanitize_text_for_vote(sample.get("category"), max_len=40),
        "sourceField": _sanitize_text_for_vote(sample.get("sourceField"), max_len=64),
        "span": _sanitize_text_for_vote(sample.get("span"), max_len=80),
        "rawSurface": _sanitize_text_for_vote(sample.get("rawSurface"), max_len=80),
        "textFields": clean_snippets,
    }


def assert_pure_text_vote_payload(payload: Mapping[str, Any]) -> None:
    """Strictly verify that an outbound chat/completions voting payload is 100% pure text."""
    if not isinstance(payload, Mapping):
        raise VotePayloadContaminationError("Vote payload must be a JSON object.")

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                ks = str(k)
                if ks in _FORBIDDEN_PAYLOAD_KEYS or ks.lower() in _FORBIDDEN_PAYLOAD_KEYS:
                    raise VotePayloadContaminationError(f"Forbidden visual/image key '{ks}' at {path}.")
                _walk(v, f"{path}.{ks}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            if _DATA_IMAGE_RE.search(node):
                raise VotePayloadContaminationError(f"Forbidden base64 data:image payload at {path}.")
            if _URL_RE.search(node):
                raise VotePayloadContaminationError(f"Forbidden URL found in pure-text vote payload at {path}.")
            if _VISUAL_LEAK_RE.search(node):
                raise VotePayloadContaminationError(f"Forbidden visual/OCR marker found in pure-text vote payload at {path}.")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise VotePayloadContaminationError("Vote payload missing non-empty 'messages' list.")
    for idx, msg in enumerate(messages):
        if not isinstance(msg, Mapping):
            raise VotePayloadContaminationError(f"messages[{idx}] must be an object.")
        if not isinstance(msg.get("content"), str):
            raise VotePayloadContaminationError(
                f"messages[{idx}].content must be a plain string (multipart/image blocks forbidden)."
            )
    _walk(payload, "$")


def build_candidate_target_options(
    *,
    m2_release: CompiledM2Release,
    attr_code: str,
    brand_scope: str,
    normalized_surface: str,
    suggested_target_concept_id: str | None = None,
    max_options: int = 40,
) -> list[dict[str, Any]]:
    """Select bounded deterministic target concept options from the release lexicon for voting."""
    lex = m2_release.lexicon
    rep_brand = m2_release.resolve_representative_concept_id(brand_scope) if brand_scope else ""
    seen_rep: set[str] = set()
    scored: list[tuple[int, str, dict[str, Any]]] = []

    surf_chars = set(normalized_surface)
    sugg_rep = m2_release.resolve_representative_concept_id(suggested_target_concept_id) if suggested_target_concept_id else None

    for cid, ent in lex.concepts.items():
        if attr_code not in ent.attributes:
            continue
        rep_cid = m2_release.resolve_representative_concept_id(cid) or cid
        if rep_cid in seen_rep:
            continue
        rep_ent = lex.concepts.get(rep_cid) or ent
        ent_brands = {m2_release.resolve_representative_concept_id(b) or b for b in rep_ent.brand_scopes}
        if rep_brand:
            if ent_brands and rep_brand not in ent_brands:
                continue
        else:
            if ent_brands:
                continue
        seen_rep.add(rep_cid)

        # Rank relevant options deterministically (suggested first, then lexical overlap)
        score = 0
        if sugg_rep and rep_cid == sugg_rep:
            score += 1000
        canon_norm = lex.normalize(rep_ent.canonical_label, attr_code=attr_code)
        if canon_norm == normalized_surface:
            score += 500
        elif normalized_surface and (normalized_surface in canon_norm or canon_norm in normalized_surface):
            score += 200
        elif surf_chars and canon_norm:
            score += len(surf_chars & set(canon_norm)) * 10
        for sf in rep_ent.surfaces[:10]:
            sf_n = lex.normalize(sf, attr_code=attr_code)
            if sf_n == normalized_surface:
                score += 400
                break
            if normalized_surface and sf_n and (normalized_surface in sf_n or sf_n in normalized_surface):
                score += 120
                break

        opt: dict[str, Any] = {
            "conceptId": rep_cid,
            "canonicalName": rep_ent.canonical_label,
        }
        if rep_ent.parent_concept_id:
            opt["parentConceptId"] = m2_release.resolve_representative_concept_id(rep_ent.parent_concept_id) or rep_ent.parent_concept_id
        scored.append((-score, rep_cid, opt))

    scored.sort(key=lambda x: (x[0], x[1]))
    return [opt for _, _, opt in scored[: max(1, int(max_options))]]


def _build_vote_response_schema() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "v4_m2_alias_vote",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["approve_alias", "reject", "abstain", "new_concept"],
                    },
                    "attr_code": {"type": "string"},
                    "brand_scope": {"type": "string"},
                    "target_concept_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "rule_kind": {
                        "anyOf": [
                            {"type": "string", "enum": ["official", "synonym", "nickname"]},
                            {"type": "null"},
                        ]
                    },
                    "applicable_categories": {"type": "array", "items": {"type": "string"}},
                    "allowed_fields": {"type": "array", "items": {"type": "string"}},
                    "brand_only": {"type": "boolean"},
                    "evidence_quotes": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": [
                    "action",
                    "attr_code",
                    "brand_scope",
                    "target_concept_id",
                    "rule_kind",
                    "applicable_categories",
                    "allowed_fields",
                    "brand_only",
                    "evidence_quotes",
                    "reason",
                ],
                "additionalProperties": False,
            },
        },
    }


def build_pure_text_vote_payload(
    *,
    candidate: Mapping[str, Any],
    m2_release: CompiledM2Release,
    model_name: str,
    max_options: int = 40,
) -> dict[str, Any]:
    """Build ONE strict pure-text OpenAI chat/completions payload for a review candidate."""
    attr_code = str(candidate.get("attrCode") or candidate.get("attr_code") or "").strip()
    brand_scope = str(candidate.get("brandScope") or candidate.get("brand_scope") or "").strip()
    norm_surf = str(candidate.get("normalizedSurface") or candidate.get("normalized_surface") or "").strip()
    raw_surf = str(candidate.get("rawSurface") or candidate.get("raw_surface") or norm_surf).strip()
    cand_kind = str(candidate.get("candidateKind") or candidate.get("candidate_kind") or "oov").strip()
    distinct_cnt = int(candidate.get("distinctItemCount") or candidate.get("distinct_item_count") or 0)
    sugg_cid = candidate.get("suggestedTargetConceptId") or candidate.get("suggested_target_concept_id")

    lex = m2_release.lexicon
    brand_name = ""
    if brand_scope and brand_scope in lex.concepts:
        brand_name = lex.concepts[brand_scope].canonical_label

    options = build_candidate_target_options(
        m2_release=m2_release,
        attr_code=attr_code,
        brand_scope=brand_scope,
        normalized_surface=norm_surf,
        suggested_target_concept_id=str(sugg_cid) if sugg_cid else None,
        max_options=max_options,
    )

    raw_samples = candidate.get("representativeSamples") or candidate.get("representative_samples") or []
    clean_samples = [
        sanitize_sample_for_pure_text_vote(s)
        for s in raw_samples[:5]
        if isinstance(s, Mapping)
    ]

    sys_prompt = (
        "You are an independent strict attribute-lexicon reviewer operating on PURE TEXT evidence only.\n"
        "Review ONE candidate surface and decide whether it maps unambiguously to an existing concept option, "
        "should be rejected, represents a new concept, or should abstain.\n"
        "HARD RULES:\n"
        "1. Rely strictly on the provided text snippets. Do not guess unstated specs, brands, or grades.\n"
        "2. NEVER merge distinct specification grades, purities, alloys, or ancestor/descendant levels.\n"
        "3. Brand-scoped attributes and nicknames MUST stay strictly inside the verified brand_scope; "
        "if brand_scope is missing or ambiguous across brands, choose `reject` or `abstain`.\n"
        "4. Color/sub-model nicknames map to their parent series unless a dedicated child series is explicitly named.\n"
        "5. Output strict JSON matching the schema with verbatim text `evidence_quotes`."
    )

    user_doc = {
        "candidate": {
            "attr_code": attr_code,
            "brand_scope": brand_scope,
            "brand_canonical_name": brand_name,
            "raw_surface": _sanitize_text_for_vote(raw_surf, max_len=80),
            "normalized_surface": _sanitize_text_for_vote(norm_surf, max_len=80),
            "candidate_kind": cand_kind,
            "distinct_item_count": distinct_cnt,
        },
        "target_options": options,
        "representative_text_samples": clean_samples,
    }

    payload: dict[str, Any] = {
        "model": str(model_name),
        "temperature": 0.0,
        "max_tokens": 512,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": _build_vote_response_schema(),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(user_doc, ensure_ascii=False, separators=(",", ":"))},
        ],
    }
    assert_pure_text_vote_payload(payload)
    return payload


def generate_vote_requests(
    store: ProductIntelStore,
    *,
    profile_id: str,
    m2_release: CompiledM2Release,
    batch_id: str | None = None,
    out_9b_path: str | Path | None = None,
    out_4b_path: str | Path | None = None,
    model_9b: str = DEFAULT_MODEL_9B,
    model_4b: str = DEFAULT_MODEL_4B,
    min_distinct_items: int = 1,
    limit: int = 500,
    max_options: int = 40,
    only_pending_votes: bool = True,
) -> dict[str, Any]:
    """Generate strict pure-text 9B and 4B voting request JSONL files for mined candidates."""
    clauses = ["profile_id = ?", "distinct_item_count >= ?"]
    params: list[Any] = [profile_id, max(1, int(min_distinct_items))]
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id)
    if only_pending_votes:
        clauses.append("vote_status IN ('pending', 'missing_vote', 'failed')")
    where = "WHERE " + " AND ".join(clauses)

    with closing(store._open_readonly_conn()) as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM pi_v4_review_candidate
            {where}
            ORDER BY distinct_item_count DESC, id ASC
            LIMIT ?
            """,
            [*params, max(1, int(limit))],
        ).fetchall()
        candidates = [store._row_to_review_candidate(r) for r in rows]

    reqs_9b: list[dict[str, Any]] = []
    reqs_4b: list[dict[str, Any]] = []
    text_only_count = 0

    for cand in candidates:
        spec_text_only = is_spec_text_only_attr(m2_release, cand["attrCode"])
        if spec_text_only:
            text_only_count += 1
        for voter, model_name, dst in (("9b", model_9b, reqs_9b), ("4b", model_4b, reqs_4b)):
            payload = build_pure_text_vote_payload(
                candidate=cand,
                m2_release=m2_release,
                model_name=model_name,
                max_options=max_options,
            )
            assert_pure_text_vote_payload(payload)
            req_sha = _sha256_json(payload)
            dst.append(
                {
                    "requestId": f"vreq_{voter}_{cand['id']}",
                    "candidateId": cand["id"],
                    "batchId": cand["batchId"],
                    "attrCode": cand["attrCode"],
                    "brandScope": cand["brandScope"],
                    "normalizedSurface": cand["normalizedSurface"],
                    "voter": voter,
                    "model": model_name,
                    "specTextOnlyAttr": spec_text_only,
                    "pureTextVerified": True,
                    "requestSha256": req_sha,
                    "payload": payload,
                }
            )

    def _write_jsonl(path_raw: str | Path | None, items: list[dict[str, Any]]) -> str | None:
        if path_raw is None:
            return None
        p = Path(path_raw).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            for item in items:
                fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")
        return str(p)

    p9 = _write_jsonl(out_9b_path, reqs_9b)
    p4 = _write_jsonl(out_4b_path, reqs_4b)

    return {
        "profileId": profile_id,
        "batchId": batch_id,
        "candidateCount": len(candidates),
        "specTextOnlyCandidateCount": text_only_count,
        "requests9bCount": len(reqs_9b),
        "requests4bCount": len(reqs_4b),
        "out9bPath": p9,
        "out4bPath": p4,
        "requests9b": reqs_9b if p9 is None else None,
        "requests4b": reqs_4b if p4 is None else None,
    }


async def execute_vote_requests_jsonl(
    *,
    requests_path: str | Path,
    out_votes_path: str | Path,
    base_url: str,
    api_key: str = "",
    concurrency: int = 8,
    timeout_seconds: float = 90.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Execute generated pure-text voting requests against an OpenAI-compatible endpoint (or mock transport)."""
    in_p = Path(requests_path).expanduser().resolve()
    if not in_p.is_file():
        raise FileNotFoundError(f"Vote requests file not found: {in_p}")
    reqs = [json.loads(ln) for ln in in_p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    clean_base = str(base_url).strip().rstrip("/")
    url = f"{clean_base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    client_kwargs: dict[str, Any] = {"timeout": float(timeout_seconds)}
    if transport is not None:
        client_kwargs["transport"] = transport

    async def _run_one(client: httpx.AsyncClient, req_rec: dict[str, Any]) -> dict[str, Any]:
        payload = req_rec["payload"]
        # Re-assert strict pure-text invariant immediately before every outbound POST
        assert_pure_text_vote_payload(payload)
        t0 = time.perf_counter()
        async with sem:
            try:
                resp = await client.post(url, json=payload, headers=headers)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                if resp.status_code < 200 or resp.status_code >= 300:
                    return {
                        "requestId": req_rec.get("requestId"),
                        "candidateId": req_rec["candidateId"],
                        "voter": req_rec["voter"],
                        "model": req_rec["model"],
                        "requestSha256": req_rec.get("requestSha256"),
                        "status": "failed",
                        "hasImage": False,
                        "errorType": "http_error",
                        "errorMessage": f"HTTP {resp.status_code}: {resp.text[:300]}",
                        "vote": None,
                        "latencyMs": latency_ms,
                        "votedAt": utc_now_iso(),
                    }
                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    raise ValueError("Missing 'choices' in chat completion response.")
                msg = choices[0].get("message") or {}
                raw_content = msg.get("content") or ""
                parsed_reasoning = msg.get("reasoning") or msg.get("reasoning_content")
                _, final_text = split_reasoning_and_content(
                    raw_content,
                    parsed_reasoning=parsed_reasoning,
                    thinking_expected=False,
                )
                vote_obj = parse_json_strict(
                    final_text,
                    response_format=payload.get("response_format"),
                    required_keys=["action", "attr_code", "brand_scope", "target_concept_id", "reason"],
                )
                return {
                    "requestId": req_rec.get("requestId"),
                    "candidateId": req_rec["candidateId"],
                    "voter": req_rec["voter"],
                    "model": req_rec["model"],
                    "requestSha256": req_rec.get("requestSha256"),
                    "status": "ok",
                    "hasImage": False,
                    "vote": vote_obj,
                    "latencyMs": latency_ms,
                    "votedAt": utc_now_iso(),
                }
            except httpx.TimeoutException as exc:
                return {
                    "requestId": req_rec.get("requestId"),
                    "candidateId": req_rec["candidateId"],
                    "voter": req_rec["voter"],
                    "model": req_rec["model"],
                    "requestSha256": req_rec.get("requestSha256"),
                    "status": "failed",
                    "hasImage": False,
                    "errorType": "timeout",
                    "errorMessage": str(exc),
                    "vote": None,
                    "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                    "votedAt": utc_now_iso(),
                }
            except Exception as exc:
                return {
                    "requestId": req_rec.get("requestId"),
                    "candidateId": req_rec["candidateId"],
                    "voter": req_rec["voter"],
                    "model": req_rec["model"],
                    "requestSha256": req_rec.get("requestSha256"),
                    "status": "failed",
                    "hasImage": False,
                    "errorType": type(exc).__name__,
                    "errorMessage": str(exc),
                    "vote": None,
                    "latencyMs": round((time.perf_counter() - t0) * 1000.0, 2),
                    "votedAt": utc_now_iso(),
                }

    async with httpx.AsyncClient(**client_kwargs) as client:
        results = list(await asyncio.gather(*(_run_one(client, r) for r in reqs)))

    out_p = Path(out_votes_path).expanduser().resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with out_p.open("w", encoding="utf-8") as fh:
        for res in results:
            fh.write(json.dumps(res, ensure_ascii=False, separators=(",", ":")) + "\n")

    ok_cnt = sum(1 for r in results if r["status"] == "ok")
    fail_cnt = len(results) - ok_cnt
    return {
        "requestsPath": str(in_p),
        "outVotesPath": str(out_p),
        "totalRequests": len(results),
        "okCount": ok_cnt,
        "failedCount": fail_cnt,
    }


def _normalize_single_vote_record(raw: Mapping[str, Any] | None) -> tuple[str, dict[str, Any] | None, str | None]:
    """Normalize one model's stored/imported vote record -> `(state, normalized_vote_dict, error_reason)`."""
    if raw is None:
        return "missing", None, "vote_missing"
    if raw.get("hasImage") or raw.get("has_image") or raw.get("payloadHasImage"):
        return "failed", None, "contaminated_image_vote"
    st = str(raw.get("status") or "ok").strip().lower()
    if st != "ok":
        return "failed", None, str(raw.get("errorType") or raw.get("errorMessage") or "vote_call_failed")
    v = raw.get("vote") if isinstance(raw.get("vote"), Mapping) else raw
    if not isinstance(v, Mapping):
        return "failed", None, "malformed_vote_object"
    action = str(v.get("action") or "").strip().lower()
    if action not in VALID_VOTE_ACTIONS:
        return "failed", None, f"invalid_action:{action}"
    attr_code = str(v.get("attr_code") or v.get("attrCode") or "").strip()
    brand_scope = str(v.get("brand_scope") or v.get("brandScope") or "").strip()
    target_cid = str(v.get("target_concept_id") or v.get("targetConceptId") or "").strip() or None
    rule_kind = str(v.get("rule_kind") or v.get("ruleKind") or "").strip().lower() or None
    app_cats = sorted(
        {str(c).strip() for c in (v.get("applicable_categories") or v.get("applicableCategories") or []) if str(c).strip()}
    )
    allowed_fields = sorted(
        {str(f).strip() for f in (v.get("allowed_fields") or v.get("allowedFields") or []) if str(f).strip()}
    )
    conds_raw = v.get("conditions") if isinstance(v.get("conditions"), Mapping) else {}
    brand_only = bool(v.get("brand_only") if "brand_only" in v else conds_raw.get("brand_only", bool(brand_scope)))
    ev_quotes = [str(q).strip() for q in (v.get("evidence_quotes") or v.get("evidenceQuotes") or []) if str(q).strip()]
    reason = str(v.get("reason") or "").strip()
    return (
        "ok",
        {
            "action": action,
            "attr_code": attr_code,
            "brand_scope": brand_scope,
            "target_concept_id": target_cid,
            "rule_kind": rule_kind,
            "applicable_categories": app_cats,
            "allowed_fields": allowed_fields,
            "brand_only": brand_only,
            "evidence_quotes": ev_quotes,
            "reason": reason,
        },
        None,
    )


def adjudicate_vote_pair(
    *,
    candidate: Mapping[str, Any],
    vote_9b_raw: Mapping[str, Any] | None,
    vote_4b_raw: Mapping[str, Any] | None,
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile | None = None,
    existing_same_key_targets: frozenset[str] = frozenset(),
) -> tuple[str, dict[str, Any]]:
    """Adjudicate 9B + 4B votes for ONE candidate into `(vote_status, detail_dict)`."""
    s9, v9, err9 = _normalize_single_vote_record(vote_9b_raw)
    s4, v4, err4 = _normalize_single_vote_record(vote_4b_raw)

    if s9 == "missing" and s4 == "missing":
        return "pending", {"reasons": ["no_votes_yet"]}
    if s9 == "failed" or s4 == "failed":
        reasons: list[str] = []
        if s9 == "failed":
            reasons.append(f"9b_failed:{err9}")
        if s4 == "failed":
            reasons.append(f"4b_failed:{err4}")
        return "failed", {"reasons": reasons}
    if s9 == "missing" or s4 == "missing":
        missing_who = "9b" if s9 == "missing" else "4b"
        return "missing_vote", {"reasons": [f"missing_{missing_who}_vote"]}

    assert v9 is not None and v4 is not None
    if v9["action"] == "abstain" or v4["action"] == "abstain":
        abstained = [m for m, v in (("9b", v9), ("4b", v4)) if v["action"] == "abstain"]
        return "abstain", {"reasons": [f"abstained:{','.join(abstained)}"]}

    lex = m2_release.lexicon
    cand_attr = str(candidate.get("attrCode") or candidate.get("attr_code") or "").strip()
    cand_brand = str(candidate.get("brandScope") or candidate.get("brand_scope") or "").strip()
    cand_brand_rep = m2_release.resolve_representative_concept_id(cand_brand) if cand_brand else ""
    cand_raw_surf = str(candidate.get("rawSurface") or candidate.get("raw_surface") or "").strip()
    cand_norm_surf = str(candidate.get("normalizedSurface") or candidate.get("normalized_surface") or "").strip()

    b9 = m2_release.resolve_representative_concept_id(v9["brand_scope"]) if v9["brand_scope"] else ""
    b4 = m2_release.resolve_representative_concept_id(v4["brand_scope"]) if v4["brand_scope"] else ""
    t9 = m2_release.resolve_representative_concept_id(v9["target_concept_id"]) if v9["target_concept_id"] else None
    t4 = m2_release.resolve_representative_concept_id(v4["target_concept_id"]) if v4["target_concept_id"] else None

    disagree_reasons: list[str] = []

    if v9["action"] != v4["action"]:
        disagree_reasons.append(f"action_mismatch:{v9['action']}!={v4['action']}")
    if v9["attr_code"] != v4["attr_code"] or (cand_attr and v9["attr_code"] != cand_attr):
        disagree_reasons.append(f"attr_mismatch:{v9['attr_code']}/{v4['attr_code']}/cand={cand_attr}")
    if b9 != b4 or (cand_brand_rep and b9 != cand_brand_rep):
        disagree_reasons.append(f"brand_scope_mismatch:{b9}/{b4}/cand={cand_brand_rep}")
    if t9 != t4:
        if t9 and t4 and lex.are_hierarchically_related(t9, t4):
            disagree_reasons.append(f"granularity_mismatch:{t9}!={t4}")
        else:
            disagree_reasons.append(f"target_mismatch:{t9}!={t4}")
    if v9["applicable_categories"] != v4["applicable_categories"]:
        disagree_reasons.append("applicable_categories_mismatch")
    if v9["allowed_fields"] != v4["allowed_fields"]:
        disagree_reasons.append("allowed_fields_mismatch")
    if bool(v9["brand_only"]) != bool(v4["brand_only"]):
        disagree_reasons.append("brand_only_condition_mismatch")

    if disagree_reasons:
        return "disagree", {
            "reasons": disagree_reasons,
            "vote9bResolved": {**v9, "brand_scope": b9, "target_concept_id": t9},
            "vote4bResolved": {**v4, "brand_scope": b4, "target_concept_id": t4},
        }

    # Both votes structurally agree; now run protection, scope, cross-brand, and multi-target guards!
    agreed_action = v9["action"]
    agreed_attr = v9["attr_code"]
    agreed_brand = b9
    agreed_target = t9

    if agreed_action == "approve_alias":
        if not agreed_target:
            return "disagree", {"reasons": ["missing_target_concept_id"]}
        target_ent = lex.concepts.get(agreed_target)
        if target_ent is None:
            return "disagree", {"reasons": [f"unknown_target_concept:{agreed_target}"]}
        if agreed_attr not in target_ent.attributes:
            return "disagree", {"reasons": [f"cross_attribute_target:{agreed_attr}->{agreed_target}"]}

        # Determine if attr is brand-scoped from profile or lexicon concept
        attr_requires_brand = bool(target_ent.brand_scopes) or target_ent.requires_brand_scope
        granularity = "coarse"
        if compiled is not None:
            for br in compiled.branches_by_category.values():
                a_def = br.effective_attrs_by_code.get(agreed_attr)
                if a_def is not None:
                    if "brand" in (a_def.get("scopeAttrCodes") or []):
                        attr_requires_brand = True
                    granularity = _attr_granularity(a_def)
                    break

        target_brands = {m2_release.resolve_representative_concept_id(b) or b for b in target_ent.brand_scopes}
        if attr_requires_brand:
            if not agreed_brand:
                return "disagree", {"reasons": ["cross_brand_confusion:missing_brand_scope"]}
            if target_brands and agreed_brand not in target_brands:
                return "disagree", {"reasons": [f"cross_brand_confusion:{agreed_brand}_not_in_{sorted(target_brands)}"]}
        elif not agreed_brand:
            # Unscoped rule must not collide across brands or violate brand_only surface restriction
            if m2_release.is_surface_brand_only(agreed_attr, cand_norm_surf):
                return "disagree", {"reasons": ["cross_brand_confusion:surface_is_brand_only"]}
            if any(
                (agreed_attr, c, cand_norm_surf) in getattr(lex, "_colliding_brand_keys", ())
                for c in ("*", *target_ent.categories)
            ):
                return "disagree", {"reasons": ["cross_brand_confusion:colliding_brand_surface"]}

        # Same-brand multi-target conflict check (against existing release rules / existing batch targets / lexicon)
        alias_sk = format_scope_key((("brand", agreed_brand),)) if agreed_brand else ""
        existing_rule = m2_release.lookup_approved_rule(agreed_attr, alias_sk, cand_norm_surf)
        if existing_rule is not None and existing_rule.target_concept_id != agreed_target:
            return "disagree", {
                "reasons": [f"same_brand_multi_target:existing_rule={existing_rule.target_concept_id}!=vote={agreed_target}"]
            }
        other_targets = {t for t in existing_same_key_targets if t and t != agreed_target}
        if other_targets:
            return "disagree", {
                "reasons": [f"same_brand_multi_target:conflicts={sorted(other_targets)}"]
            }

        # Protected-feature & hierarchy collapse guard
        extra_pf = m2_release.protected_feature_res.get(agreed_attr, ())
        if not _passes_protected_feature_guard(
            attr_code=agreed_attr,
            granularity=granularity,
            raw_surface=cand_raw_surf or cand_norm_surf,
            target_concept_id=agreed_target,
            m2_release=m2_release,
            extra_res=extra_pf,
        ):
            return "disagree", {"reasons": [f"protection_conflict:{cand_raw_surf}->{agreed_target}"]}

        return "agree", {
            "reasons": ["unanimous_and_verified"],
            "agreedAction": agreed_action,
            "agreedAttrCode": agreed_attr,
            "agreedBrandScope": agreed_brand,
            "agreedTargetConceptId": agreed_target,
            "agreedTargetCanonicalName": target_ent.canonical_label,
            "agreedRuleKind": v9["rule_kind"] or ("nickname" if agreed_brand else "synonym"),
            "agreedApplicableCategories": v9["applicable_categories"],
            "agreedAllowedFields": v9["allowed_fields"],
            "agreedBrandOnly": bool(v9["brand_only"]),
        }

    # Unanimous reject or new_concept
    return "agree", {
        "reasons": [f"unanimous_{agreed_action}"],
        "agreedAction": agreed_action,
        "agreedAttrCode": agreed_attr,
        "agreedBrandScope": agreed_brand,
        "agreedTargetConceptId": agreed_target,
        "agreedRuleKind": v9["rule_kind"],
        "agreedApplicableCategories": v9["applicable_categories"],
        "agreedAllowedFields": v9["allowed_fields"],
        "agreedBrandOnly": bool(v9["brand_only"]),
    }


def _load_votes_map(votes_input: str | Path | Iterable[Mapping[str, Any]] | None) -> dict[str, dict[str, Any]]:
    if votes_input is None:
        return {}
    records: Iterable[Mapping[str, Any]]
    if isinstance(votes_input, (str, Path)):
        p = Path(votes_input).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Votes file not found: {p}")
        text = p.read_text(encoding="utf-8").strip()
        if not text:
            return {}
        if text.startswith("["):
            records = json.loads(text)
        else:
            records = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    else:
        records = votes_input

    out: dict[str, dict[str, Any]] = {}
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        cid = str(rec.get("candidateId") or rec.get("candidate_id") or "").strip()
        if cid:
            out[cid] = dict(rec)
    return out


def import_votes_to_store(
    store: ProductIntelStore,
    *,
    profile_id: str,
    m2_release: CompiledM2Release,
    compiled: CompiledV4Profile | None = None,
    votes_9b: str | Path | Iterable[Mapping[str, Any]] | None = None,
    votes_4b: str | Path | Iterable[Mapping[str, Any]] | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """Import 9B and/or 4B vote records into `pi_v4_review_candidate` and adjudicate `vote_status`."""
    map_9b = _load_votes_map(votes_9b)
    map_4b = _load_votes_map(votes_4b)
    all_cids = sorted(set(map_9b.keys()) | set(map_4b.keys()))
    if not all_cids and not batch_id:
        return {"updatedCount": 0, "byVoteStatus": {}, "notFoundCandidateIds": []}

    now = utc_now_iso()
    status_counts: Counter[str] = Counter()
    not_found: list[str] = []

    with store._lock, closing(store._connect()) as conn, conn:
        store._check_profile_maintenance_conn(conn, profile_id)
        if all_cids:
            found_rows: list[sqlite3.Row] = []
            for off in range(0, len(all_cids), 400):
                sl = all_cids[off : off + 400]
                ph = ",".join("?" for _ in sl)
                found_rows.extend(
                    conn.execute(
                        f"SELECT * FROM pi_v4_review_candidate WHERE profile_id = ? AND id IN ({ph})",
                        [profile_id, *sl],
                    ).fetchall()
                )
            found_by_id = {str(r["id"]): store._row_to_review_candidate(r) for r in found_rows}
            not_found = [cid for cid in all_cids if cid not in found_by_id]
            target_cands = [found_by_id[cid] for cid in all_cids if cid in found_by_id]
        else:
            rows = conn.execute(
                "SELECT * FROM pi_v4_review_candidate WHERE profile_id = ? AND batch_id = ?",
                (profile_id, batch_id),
            ).fetchall()
            target_cands = [store._row_to_review_candidate(r) for r in rows]

        # Pre-check existing approved/unpublished targets per (attr_code, brand_scope, normalized_surface)
        approved_targets_by_key: dict[tuple[str, str, str], set[str]] = {}
        for r in conn.execute(
            """
            SELECT attr_code, brand_scope, normalized_surface, target_concept_id
            FROM pi_v4_review_candidate
            WHERE profile_id = ? AND review_status = 'approved' AND target_concept_id IS NOT NULL
            """,
            (profile_id,),
        ).fetchall():
            k = (str(r["attr_code"]), str(r["brand_scope"] or ""), str(r["normalized_surface"]))
            approved_targets_by_key.setdefault(k, set()).add(str(r["target_concept_id"]))

        updates: list[tuple[Any, ...]] = []
        for cand in target_cands:
            cid = cand["id"]
            v9_eff = map_9b.get(cid, cand.get("vote9b"))
            v4_eff = map_4b.get(cid, cand.get("vote4b"))
            k_same = (cand["attrCode"], cand["brandScope"], cand["normalizedSurface"])
            existing_targets = frozenset(approved_targets_by_key.get(k_same, set()))

            v_status, v_detail = adjudicate_vote_pair(
                candidate=cand,
                vote_9b_raw=v9_eff,
                vote_4b_raw=v4_eff,
                m2_release=m2_release,
                compiled=compiled,
                existing_same_key_targets=existing_targets,
            )
            status_counts[v_status] += 1

            sugg_act = cand.get("suggestedAction")
            sugg_cid = cand.get("suggestedTargetConceptId")
            sugg_name = cand.get("suggestedTargetName")
            sugg_rk = cand.get("suggestedRuleKind") or "nickname"
            if v_status == "agree":
                sugg_act = v_detail.get("agreedAction") or sugg_act
                if v_detail.get("agreedAction") == "approve_alias":
                    sugg_cid = v_detail.get("agreedTargetConceptId")
                    sugg_name = v_detail.get("agreedTargetCanonicalName")
                    sugg_rk = v_detail.get("agreedRuleKind") or sugg_rk

            updates.append(
                (
                    json.dumps(v9_eff, ensure_ascii=False, separators=(",", ":")) if v9_eff is not None else None,
                    json.dumps(v4_eff, ensure_ascii=False, separators=(",", ":")) if v4_eff is not None else None,
                    v_status,
                    json.dumps(v_detail, ensure_ascii=False, separators=(",", ":")),
                    sugg_act,
                    sugg_cid,
                    sugg_name,
                    sugg_rk,
                    now,
                    cid,
                )
            )

        if updates:
            conn.executemany(
                """
                UPDATE pi_v4_review_candidate
                SET vote_9b_json = ?,
                    vote_4b_json = ?,
                    vote_status = ?,
                    vote_detail_json = ?,
                    suggested_action = ?,
                    suggested_target_concept_id = ?,
                    suggested_target_name = ?,
                    suggested_rule_kind = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                updates,
            )

    return {
        "updatedCount": len(updates),
        "byVoteStatus": dict(status_counts),
        "notFoundCandidateIds": not_found,
    }


def export_review_tables(
    store: ProductIntelStore,
    *,
    profile_id: str,
    batch_id: str | None = None,
    out_json_path: str | Path | None = None,
    out_md_path: str | Path | None = None,
    review_status: str = "pending",
    limit: int = 1000,
) -> dict[str, Any]:
    """Export structured JSON + concise Markdown review tables split by `agree` vs `disagree` vs other."""
    page = store.list_review_candidates(
        profile_id=profile_id,
        batch_id=batch_id,
        review_status=review_status,
        limit=limit,
        offset=0,
    )
    cands = page["candidates"]
    agree_list = [c for c in cands if c["voteStatus"] == "agree"]
    disagree_list = [c for c in cands if c["voteStatus"] == "disagree"]
    other_list = [c for c in cands if c["voteStatus"] not in ("agree", "disagree")]

    report = {
        "profileId": profile_id,
        "batchId": batch_id,
        "exportedAt": utc_now_iso(),
        "total": page["total"],
        "summary": page["summary"],
        "agreeCount": len(agree_list),
        "disagreeCount": len(disagree_list),
        "otherCount": len(other_list),
        "agree": agree_list,
        "disagree": disagree_list,
        "other": other_list,
    }

    if out_json_path is not None:
        jp = Path(out_json_path).expanduser().resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if out_md_path is not None:
        lines: list[str] = [
            f"# M2 待审候选表（batch={batch_id or 'all'}）",
            "",
            f"- 总计：{len(cands)}（一致 agree：{len(agree_list)}，分歧 disagree：{len(disagree_list)}，缺票/失败/弃权/待投：{len(other_list)}）",
            "",
            "## 1. 两模型一致（agree，供主对话核对批量批准并抽 10% 复查）",
            "",
            "| candidateId | 属性 | 品牌作用域 | 词面 | 去重商品数 | 建议动作 | 目标概念 | 样本片段 |",
            "|---|---|---|---|---:|---|---|---|",
        ]
        for c in agree_list:
            samp = (c["representativeSamples"] or [{}])[0]
            snip = str(samp.get("span") or samp.get("rawSurface") or "")[:40]
            lines.append(
                f"| {c['id']} | {c['attrCode']} | {c['brandScope'] or '-'} | {c['rawSurface']} | "
                f"{c['distinctItemCount']} | {c.get('suggestedAction') or '-'} | "
                f"{c.get('suggestedTargetConceptId') or '-'} ({c.get('suggestedTargetName') or ''}) | {snip} |"
            )
        lines.extend(
            [
                "",
                "## 2. 分歧 / 易混 / 保护冲突（disagree，短表交用户裁定）",
                "",
                "| candidateId | 属性 | 品牌作用域 | 词面 | 去重商品数 | 分歧原因 | 9B 票 | 4B 票 |",
                "|---|---|---|---|---:|---|---|---|",
            ]
        )
        for c in disagree_list:
            reasons = "; ".join((c.get("voteDetail") or {}).get("reasons") or [])
            v9 = (c.get("vote9b") or {}).get("vote") or c.get("vote9b") or {}
            v4 = (c.get("vote4b") or {}).get("vote") or c.get("vote4b") or {}
            v9_s = f"{v9.get('action')}:{v9.get('target_concept_id')}" if isinstance(v9, Mapping) else "-"
            v4_s = f"{v4.get('action')}:{v4.get('target_concept_id')}" if isinstance(v4, Mapping) else "-"
            lines.append(
                f"| {c['id']} | {c['attrCode']} | {c['brandScope'] or '-'} | {c['rawSurface']} | "
                f"{c['distinctItemCount']} | {reasons} | {v9_s} | {v4_s} |"
            )
        mp = Path(out_md_path).expanduser().resolve()
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return report
